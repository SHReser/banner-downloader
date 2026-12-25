"""Rich-first job progress; static cards retain their existing transport policy.

PTB 22.8 preserves unknown widget updates in Update.api_kwargs; the existing
application owns dispatch. No second poller or separate HTTP client is used.
"""
from html.parser import HTMLParser
from collections.abc import Mapping
from hashlib import sha256
import logging
import json
import math
import re
import unicodedata
import zlib

import progress_view as pv
from types import SimpleNamespace
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Message
from telegram.error import BadRequest, EndPointNotFound, Forbidden

import message_ui as ui


logger = logging.getLogger(__name__)


class ProgressRenderRejected(RuntimeError):
    """The server definitively refused Rich progress; no job may start."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__("Progress rendering rejected: " + reason)


class ProgressRenderUnconfirmed(RuntimeError):
    """A request returned without confirming the requested Rich photo/buttons."""


def _rejection_reason(exc):
    reason = str(exc).casefold().replace("_", " ")
    if isinstance(exc, EndPointNotFound):
        return "endpoint_unavailable"
    if "photos forbidden" in reason or "send photos" in reason or "send media" in reason:
        return "photo_forbidden"
    if "rich" in reason and ("not allowed" in reason or "forbidden" in reason):
        return "rich_forbidden"
    if isinstance(exc, Forbidden):
        return "chat_forbidden"
    if "parse" in reason or "invalid" in reason or "entity" in reason:
        return "invalid_rich"
    return "bad_request"


def _progress_rejection(endpoint, exc):
    reason = _rejection_reason(exc)
    logger.warning("BANNER_PROGRESS_RENDER outcome=rejected endpoint=%s reason=%s error=%s reason_sha256=%s",
                   endpoint, reason, type(exc).__name__, sha256(str(exc).encode()).hexdigest())
    return ProgressRenderRejected(reason)


def _progress_receipt(bot, result, chat_id, *, message_id=None, thread_id=None, actions=()):
    """A local Rich flag or an ID alone is not a receipt for a progress image."""
    if isinstance(result, Message):
        result = result.to_dict()
    valid = isinstance(result, Mapping)
    mid = result.get("message_id") if valid else None
    chat = result.get("chat") if valid else None
    valid = (valid and type(mid) is int and mid > 0 and
             (message_id is None or mid == message_id) and
             isinstance(chat, Mapping) and type(chat.get("id")) is int and chat["id"] == chat_id)
    if valid and thread_id is not None:
        valid = result.get("message_thread_id") == thread_id
    rich = result.get("rich_message") if valid else None
    blocks = rich.get("blocks") if isinstance(rich, Mapping) else None
    valid = valid and isinstance(blocks, (list, tuple)) and 1 <= len(blocks) <= 500
    photo, callbacks = False, []
    if valid:
        for block in blocks:
            if not isinstance(block, Mapping):
                valid = False
                break
            if block.get("type") == "photo":
                sizes = block.get("photo")
                if isinstance(sizes, (list, tuple)) and 1 <= len(sizes) <= 20:
                    photo = photo or any(isinstance(size, Mapping) and
                        isinstance(size.get("file_id"), str) and bool(size["file_id"]) and
                        isinstance(size.get("file_unique_id"), str) and bool(size["file_unique_id"]) and
                        type(size.get("width")) is int and size["width"] > 0 and
                        type(size.get("height")) is int and size["height"] > 0 for size in sizes)
            if block.get("type") == "buttons":
                row = block.get("buttons")
                if not isinstance(row, (list, tuple)) or len(row) > 20:
                    valid = False
                    break
                callbacks.extend(b.get("callback_data") for b in row if isinstance(b, Mapping))
    markup = result.get("reply_markup") if isinstance(result, Mapping) else None
    if markup is not None:
        valid = valid and isinstance(markup, Mapping) and not markup.get("inline_keyboard")
    expected = [a["data"] for a in actions if a.get("data")]
    valid = valid and photo and all(callbacks.count(data) == 1 for data in expected)
    if not valid:
        logger.warning("BANNER_PROGRESS_RENDER outcome=unconfirmed endpoint=%s reason=receipt_mismatch",
                       "sendRichMessage" if message_id is None else "editMessageText")
        raise ProgressRenderUnconfirmed("Rich progress photo and body buttons were not confirmed")
    logger.info("BANNER_PROGRESS_RENDER outcome=confirmed endpoint=%s photo=true body_buttons=%s",
                "sendRichMessage" if message_id is None else "editMessageText", bool(expected))
    return mid


async def progress_failure(bot, chat_id, reason, *, reply_to_message_id=None, message_thread_id=None, started=False):
    """Explain a definitive failure, without presenting a text card as progress."""
    state = "任务已停止。" if started else "任务未开始。"
    detail = ("当前聊天不允许机器人发送图片，" + state + "请允许机器人发送图片后重新提交。" if reason == "photo_forbidden"
              else "Telegram 未接受进度卡，" + state + "请稍后重新提交或联系管理员。")
    content = ui.notice("无法显示下载进度", detail, prefer_rich=True)
    data = {"chat_id": chat_id, **_rich_data(content, []),
            **({"reply_parameters": {"message_id": reply_to_message_id}} if reply_to_message_id else {}),
            **({"message_thread_id": message_thread_id} if message_thread_id else {})}
    try:
        await rich_call(bot, "sendRichMessage", data)
    except (BadRequest, EndPointNotFound, Forbidden):
        # Explicit failure notification only: never a fake queue card or keyboard.
        try:
            await bot.send_message(chat_id=chat_id, text=str(content), parse_mode="HTML",
                                   disable_web_page_preview=True, reply_to_message_id=reply_to_message_id,
                                   message_thread_id=message_thread_id)
        except (BadRequest, EndPointNotFound, Forbidden) as exc:
            logger.warning("BANNER_PROGRESS_NOTICE outcome=rejected error=%s", type(exc).__name__)


async def api_call(bot, endpoint, data):
    if hasattr(bot, "do_api_request"):
        return await bot.do_api_request(endpoint, api_kwargs=data)
    return await bot._post(endpoint, data)


async def rich_call(bot, endpoint, data):
    """Call a Rich Message endpoint with bounded request timeouts."""
    payload = dict(data)
    if hasattr(bot, "do_api_request"):
        return await bot.do_api_request(endpoint, api_kwargs=payload,
                                        read_timeout=30, write_timeout=30,
                                        connect_timeout=15, pool_timeout=15)
    return await bot._post(endpoint, payload,
                           read_timeout=30, write_timeout=30,
                           connect_timeout=15, pool_timeout=15)


def _rich_data(content, actions):
    rich, image = pv.rich_payload(content, actions)
    data = {"rich_message": rich}
    if image is not None:
        upload = InputFile(image, filename="progress.png", attach=True)
        rich["media"][0]["media"]["media"] = upload.attach_uri
        data["progress_image"] = upload
    return data


class _Plain(HTMLParser):
    def __init__(self, value):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.feed(str(value))
        self.close()

    def handle_data(self, value):
        self.parts.append(value)

    def handle_starttag(self, tag, attrs):
        if tag in {"br", "blockquote"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.parts.append("\n")


def plain(value):
    return "".join(_Plain(value).parts).strip()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _js(value):
    return _json(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def actions_for(content, reply_markup=None):
    result = [dict(action) for action in getattr(content, "actions", ())]
    if reply_markup:
        for row in reply_markup.inline_keyboard:
            for button in row:
                if button.url:
                    result.append({"text": button.text, "url": button.url})
                elif button.callback_data:
                    result.append({"text": button.text, "callback_data": button.callback_data})
    seen, unique = set(), []
    for action in result:
        if (getattr(content, "progress", None) is not None
                and action.get("command") in {"cancel", "refresh"}):
            action["scope"] = "job"
        key = (action.get("command"), action.get("url"), action.get("callback_data"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(action)
    return unique


def _data(action):
    if action.get("command") in ui.COMMAND_LABELS:
        return ("card:job:" if action.get("scope") == "job" else "card:cmd:") + action["command"]
    value = action.get("callback_data", "")
    return value if isinstance(value, str) and 0 < len(value.encode("utf-8")) <= 64 else None


def _widget_url(url):
    """Only use HTTPS links through the Widget's documented openLink methods.

    Telegram user-ID links use Rich Message buttons; Widget JavaScript does
    not assume that openTelegramLink accepts the tg://user scheme.
    """
    try:
        parsed = urlsplit(url)
        return (isinstance(url, str) and len(url) <= 256 and parsed.scheme == "https"
                and bool(parsed.hostname) and parsed.username is None and parsed.password is None)
    except (TypeError, ValueError):
        return False


def keyboard(content, reply_markup=None, *, widget=False):
    rows = []
    for action in actions_for(content, reply_markup):
        url, data = action.get("url"), _data(action)
        if widget and (not url or _widget_url(url)):
            continue
        if url:
            button = InlineKeyboardButton(action["text"], url=url, style="primary")
        elif data:
            button = InlineKeyboardButton(action["text"], callback_data=data, style="primary")
        else:
            continue
        rows.append({**action, "button": button})
    grouped = [[action["button"] for action in row] for row in ui.action_rows(rows)]
    return InlineKeyboardMarkup(grouped) if grouped else None


def widget_actions(content, reply_markup=None):
    result = []
    for action in actions_for(content, reply_markup):
        url, data = action.get("url"), _data(action)
        if url and _widget_url(url):
            parsed = urlsplit(url)
            if parsed.hostname.lower() in {"t.me", "telegram.me", "telegram.dog"}:
                url = parsed._replace(netloc="t.me").geturl()
            result.append({"text": action["text"], "url": url,
                           **({"row": action["row"]} if "row" in action else {})})
        elif data:
            result.append({"text": action["text"], "data": data,
                           **({"row": action["row"]} if "row" in action else {})})
    return result[:20]


def rich_actions(content, reply_markup=None):
    """Map supported URL and callback actions to buttons inside Rich Messages."""
    result = []
    for action in actions_for(content, reply_markup):
        url, data = action.get("url"), _data(action)
        if url:
            try:
                parsed = urlsplit(url)
                web = (parsed.scheme == "https" and bool(parsed.hostname)
                       and parsed.username is None and parsed.password is None)
                user = (parsed.scheme == "tg" and parsed.netloc == "user"
                        and re.fullmatch(r"id=[1-9][0-9]*", parsed.query) is not None)
                if len(url) <= 256 and (web or user):
                    result.append({"text": action["text"], "url": url,
                           **({"row": action["row"]} if "row" in action else {})})
            except (TypeError, ValueError):
                continue
        elif data:
            result.append({"text": action["text"], "data": data,
                           **({"row": action["row"]} if "row" in action else {})})
    return result[:20]


def card_state(content, reply_markup=None):
    progress = getattr(content, "progress", None)
    if progress is not None:
        return json.loads(pv.state(content, _progress_actions(content, reply_markup)))
    rendered = plain(content)
    title, _, detail = rendered.partition("\n")
    state = {"title": title, "detail": detail.strip(), "actions": widget_actions(content, reply_markup),
             "progress": None}
    return state


def _trim_utf8(value, size):
    raw = str(value).encode("utf-8", errors="replace")
    return raw[:max(0, size)].decode("utf-8", errors="ignore")


def compact_state(content, reply_markup=None):
    """The API measures UTF-8 bytes, not Python characters or visible length."""
    state = card_state(content, reply_markup)
    for field in ["detail", "banner", "eta", "status", "title"]:
        if len(_json(state).encode("utf-8")) <= 1024:
            break
        excess = len(_json(state).encode("utf-8")) - 1024
        current = str(state.get(field, ""))
        state[field] = _trim_utf8(current, len(current.encode("utf-8")) - excess - 8)
    if len(_json(state).encode("utf-8")) > 1024:
        # All built-in edit states have at most three buttons. Do not silently
        # truncate an action or its callback payload if a caller violates that.
        raise ValueError("Widget update exceeds state byte budget")
    return _json(state)


_WIDGET = r'''<style>body{font-family:system-ui;color:var(--tg-theme-text-color)}.card{padding:4px}h3{margin:0 0 8px}.name{font-weight:600;overflow-wrap:anywhere}.detail{white-space:pre-line;overflow-wrap:anywhere}.track{height:8px;border-radius:8px;background:var(--tg-theme-secondary-bg-color);margin:12px 0}.fill{height:100%;width:0%;border-radius:8px;background:var(--tg-theme-button-color)}#buttons{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}button{width:100%;margin:0;min-width:0}small{color:var(--tg-theme-hint-color)}</style><div class="card"><h3 id="title"></h3><p id="banner" class="name"></p><p id="value"></p><div id="track" class="track"><div class="fill"></div></div><p id="detail" class="detail"></p><div id="buttons">__BUTTONS__</div><small id="status"></small></div><script>var base=__BASE__;function draw(){var d;try{d=JSON.parse(TelegramWidget.chatData||"{}")}catch(e){d={}}var s=Object.assign({},base,d);document.getElementById("title").textContent=s.title||"Banner";var n=document.getElementById("banner");n.textContent=s.banner||"";n.style.display=s.banner?"block":"none";var p=typeof s.progress==="number";var v=document.getElementById("value");v.style.display=p?"block":"none";document.getElementById("track").style.display=p?"block":"none";if(p){var pct=Math.max(0,Math.min(100,s.progress));v.textContent=(s.status||"下载中")+" · "+pct.toFixed(1)+"%";document.querySelector(".fill").style.width=pct+"%"}document.getElementById("detail").textContent=(s.eta?"预计剩余："+s.eta+"\n":"")+(s.detail||"");var a=s.actions||[];for(var i=0;i<20;i++){var b=document.getElementById("b"+i),x=a[i];b.style.display=x?"block":"none";if(x){b.style.gridColumn=x.row&&((a[i-1]||{}).row===x.row||(a[i+1]||{}).row===x.row)?"span 1":"1 / -1";b.style.whiteSpace=x.row?"nowrap":"normal";b.textContent=x.text;b.onclick=(function(y){return function(){if(y.url){if(y.url.indexOf("tg://")===0||y.url.indexOf("https://t.me/")===0){TelegramWidget.openTelegramLink(y.url)}else{TelegramWidget.openLink(y.url)}return}var q=TelegramWidget.request(y.data);document.getElementById("status").textContent="正在处理…";q.then(function(r){var a;try{a=JSON.parse(r.result||"{}")}catch(e){a={}}document.getElementById("status").textContent=a.message||"操作已提交"}).catch(function(){document.getElementById("status").textContent="请求未完成，请稍后重试"})}})(x)}}}TelegramWidget.onEvent("chatDataChanged",draw);draw();TelegramWidget.ready();</script>'''


def widget_html(content, reply_markup=None):
    if getattr(content, "progress", None) is not None:
        return pv.widget_html(content, _progress_actions(content, reply_markup))
    buttons = "".join(f'<button id="b{i}"></button>' for i in range(20))
    return _WIDGET.replace("__BUTTONS__", buttons).replace("__BASE__", _js(card_state(content, reply_markup)))


def _progress_actions(content, reply_markup=None):
    selected = []
    for action in actions_for(content, reply_markup):
        if action.get("command") == "cancel":
            selected.append({"text": action["text"], "data": "card:job:cancel"})
        elif action.get("callback_data"):
            data = _data(action)
            if data:
                selected.append({"text": action["text"], "data": data})
    return selected[:1]


def fits_height(content, reply_markup=None):
    """Avoid clipping long lists in a non-scrolling 600px widget bubble."""
    state = card_state(content, reply_markup)
    value = state["title"] + "\n" + (state.get("banner", "") + "\n" + state.get("status", "")
                                     if state["progress"] is not None else state["detail"])
    lines = 0
    for line in value.splitlines():
        units = sum(2 if unicodedata.east_asian_width(char) in {"F", "W"} else 1 for char in line)
        lines += max(1, math.ceil(units / 32))
    return 32 + lines * 20 + len(ui.action_rows(state["actions"])) * 42 + (40 if state["progress"] is not None else 0) <= 560


class CardMessage:
    def __init__(self, bot, chat_id, message_id, content, *, is_widget, chat_type="private", reply_markup=None, is_rich=False):
        self.bot, self.chat_id, self.message_id = bot, chat_id, message_id
        self.chat = SimpleNamespace(id=chat_id, type=chat_type)
        self.is_widget, self.is_rich = is_widget, is_rich
        self.content, self.reply_markup = content, reply_markup

    async def edit_text(self, content, **kwargs):
        unchanged = (self.is_rich and getattr(content, 'progress', None) is not None and
                     getattr(self.content, 'progress', None) is not None and
                     pv.rich_payload(content, _progress_actions(content, kwargs.get('reply_markup'))) ==
                     pv.rich_payload(self.content, _progress_actions(self.content, self.reply_markup)))
        await edit(self.bot, self.chat_id, self.message_id, content, is_widget=self.is_widget,
                   is_rich=self.is_rich, reply_markup=kwargs.get("reply_markup"), not_modified_ok=unchanged)
        self.content = content
        self.reply_markup = kwargs.get("reply_markup")
        return self

    async def refresh(self):
        return await self.edit_text(self.content, reply_markup=self.reply_markup)

    async def delete(self):
        return await self.bot.delete_message(chat_id=self.chat_id, message_id=self.message_id)

    async def reply_text(self, content, **kwargs):
        return await send(self.bot, self.chat_id, content, chat_type=self.chat.type,
                          reply_markup=kwargs.get("reply_markup"))

    def get_bot(self):
        return self.bot


async def _try_static_widget(bot, chat_id, content, chat_type, reply_markup,
                             reply_to_message_id, message_thread_id):
    markup = keyboard(content, reply_markup, widget=True)
    html = widget_html(content, reply_markup)
    encoded = html.encode("utf-8")
    within_widget_budget = len(encoded) <= 32768 and len(zlib.compress(encoded, 9)) <= 4096
    rich_required = any(str(action.get("url", "")).startswith("tg://user?")
                        for action in actions_for(content, reply_markup))
    if (not rich_required and not getattr(content, "prefer_rich", False) and chat_type == "private" and within_widget_budget and fits_height(content, reply_markup)
            and (hasattr(bot, "do_api_request") or hasattr(bot, "_post"))):
        data = {"chat_id": chat_id, "html": html,
                "allow_queries": True, "caption": "Banner Bot · 交互卡片"}
        if markup:
            data["reply_markup"] = markup.to_dict()
        if reply_to_message_id:
            data["reply_parameters"] = {"message_id": reply_to_message_id}
        if message_thread_id:
            data["message_thread_id"] = message_thread_id
        try:
            result = await api_call(bot, "sendWidget", data)
            if isinstance(result, Message):
                result = result.to_dict()
            if (not isinstance(result, Mapping) or type(result.get("message_id")) is not int
                    or result["message_id"] <= 0):
                logger.warning("BANNER_WIDGET outcome=unconfirmed reason=receipt_mismatch")
                raise ProgressRenderUnconfirmed("Widget response did not confirm a message ID")
            response_chat = result.get("chat")
            if (response_chat is not None
                    and (not isinstance(response_chat, Mapping)
                         or type(response_chat.get("id")) is not int
                         or response_chat["id"] != chat_id)):
                logger.warning("BANNER_WIDGET outcome=unconfirmed reason=chat_mismatch")
                raise ProgressRenderUnconfirmed("Widget response chat does not match request")
            return CardMessage(bot, chat_id, result["message_id"], content, is_widget=True,
                               chat_type=chat_type, reply_markup=reply_markup)
        except (BadRequest, EndPointNotFound):
            # A negative API response has no ambiguous successful delivery.
            # Network errors are propagated instead of creating duplicates.
            pass
    return None


async def send(bot, chat_id, content, *, chat_type="private", reply_markup=None,
               reply_to_message_id=None, message_thread_id=None):
    if getattr(content, "progress", None) is not None:
        # No Widget preflight or media creation, even for the initial private queue card.
        actions = _progress_actions(content, reply_markup)
    else:
        widget = await _try_static_widget(bot, chat_id, content, chat_type, reply_markup,
                                          reply_to_message_id, message_thread_id)
        if widget is not None:
            return widget
        actions = rich_actions(content, reply_markup)
    data = {"chat_id": chat_id, **_rich_data(content, actions),
            **({"reply_parameters": {"message_id": reply_to_message_id}} if reply_to_message_id else {}),
            **({"message_thread_id": message_thread_id} if message_thread_id else {})}
    try:
        result = await rich_call(bot, "sendRichMessage", data)
        if getattr(content, "progress", None) is not None:
            _progress_receipt(bot, result, chat_id, thread_id=message_thread_id, actions=actions)
        return CardMessage(bot, chat_id, result["message_id"], content, is_widget=False,
                           chat_type=chat_type, reply_markup=reply_markup, is_rich=True)
    except (BadRequest, EndPointNotFound, Forbidden) as exc:
        if getattr(content, "progress", None) is not None:
            raise _progress_rejection("sendRichMessage", exc) from exc
        if isinstance(exc, Forbidden):
            raise
        # Static menus retain their explicit-rejection compatibility policy.
        result = await bot.send_message(
            chat_id=chat_id, text=str(content), parse_mode="HTML", disable_web_page_preview=True,
            reply_markup=keyboard(content, reply_markup), reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id)
        return CardMessage(bot, chat_id, result.message_id, content, is_widget=False,
                           chat_type=chat_type, reply_markup=reply_markup)


async def edit(bot, chat_id, message_id, content, *, is_widget=False, is_rich=False, reply_markup=None,
               not_modified_ok=False):
    if is_widget:
        # Already-sent widgets cannot replace their HTML. Old menu widgets use
        # native grouped buttons during navigation, including tg://user links.
        legacy_menu = getattr(content, "prefer_rich", False)
        if legacy_menu:
            value = json.loads(compact_state(content, reply_markup))
            value["actions"] = []
            state = _json(value)
        else:
            state = compact_state(content, reply_markup)
        try:
            await api_call(bot, "editMessageWidgetData", {"chat_id": chat_id, "message_id": message_id,
                                                          "chat_data": state})
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
        if legacy_menu:
            try:
                await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id,
                                                     reply_markup=keyboard(content, reply_markup))
            except BadRequest as exc:
                if "message is not modified" not in str(exc).lower():
                    raise
        return
    if is_rich:
        actions = (_progress_actions(content, reply_markup)
                   if getattr(content, "progress", None) is not None
                   else rich_actions(content, reply_markup))
        data = {"chat_id": chat_id, "message_id": message_id, **_rich_data(content, actions),
                "reply_markup": {"inline_keyboard": []}}
        try:
            result = await rich_call(bot, "editMessageText", data)
        except (BadRequest, EndPointNotFound, Forbidden) as exc:
            reason = str(exc).casefold().removeprefix('bad request: ').rstrip('.')
            if not_modified_ok and isinstance(exc, BadRequest) and reason == 'message is not modified':
                return
            if getattr(content, "progress", None) is not None:
                raise _progress_rejection("editMessageText", exc) from exc
            raise
        if getattr(content, "progress", None) is not None:
            _progress_receipt(bot, result, chat_id, message_id=message_id, actions=actions)
        return
    await bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=str(content),
                               parse_mode="HTML", disable_web_page_preview=True,
                               reply_markup=keyboard(content, reply_markup))


async def answer_widget(bot, query_id, message, *, ok=True):
    payload = {"ok": ok, "message": _trim_utf8(message, 750)}
    while len(_json(payload).encode("utf-8")) > 1024:
        excess = len(_json(payload).encode("utf-8")) - 1024
        payload["message"] = _trim_utf8(payload["message"], len(payload["message"].encode("utf-8")) - excess - 8)
    return await api_call(bot, "answerWidgetQuery", {
        "widget_query_id": query_id,
        "data": _json(payload),
    })
