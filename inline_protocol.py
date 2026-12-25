"""Telegram inline result, exact-message status and owner-scoped controls (PTB 22.8)."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
import logging
import re
import secrets
import time

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, InlineQueryResultArticle,
                      InputFile, InputMessageContent, InputTextMessageContent, Message, Update)
from telegram.error import BadRequest, TelegramError
from telegram.ext import CallbackQueryHandler, ChosenInlineResultHandler, filters

from message_cards import keyboard, rich_call
import message_ui as ui
import progress_view as pv
from task_queue import DownloadJob, QueueFull

logger = logging.getLogger(__name__)
QUEUED = "排队中 · 0%"
NO_STORAGE = "未配置 Inline 文件储存会话，任务未入队。请联系管理员。"
HELP = "在输入框中输入 @机器人 和 Banner 链接或 ID，选择结果。若进度没有更新，请点原消息的「启动下载」。"
DONE_HELP = "card:done:start"
REFRESH = "card:job:refresh"
CANCEL = "card:job:cancel"
START = "inl:start:"
REPLY = "inl:reply:"
REPLY_HELP = "收到调用消息后，机器人会回复进度和文件。请将机器人加入群组并允许发送消息；若正在回复其他机器人，请取消回复后重新发送。两人私聊不支持此方式。"
TOKEN = re.compile(r"[A-Za-z0-9_-]{24}\Z", re.ASCII)
STORE_KEY = "_inline_protocol_requests_v1"


@dataclass(frozen=True)
class _Request:
    owner: int
    banner: str
    expires: float
    startable: bool
    reply_mode: bool = False


class _Store:
    """Event-loop owned. Never evict a live claim to make room for a replay."""

    def __init__(self, *, ttl=900, max_requests=4096, max_claims=8192, clock=time.monotonic):
        self.ttl, self.max_requests, self.max_claims = ttl, max_requests, max_claims
        self.clock = clock
        self.requests = OrderedDict()
        self.claims = OrderedDict()
        self.reply_sources = {}

    def prune(self):
        now = self.clock()
        while self.requests and next(iter(self.requests.values())).expires <= now:
            self.requests.popitem(last=False)
        while self.claims and next(iter(self.claims.values())) <= now:
            key, _ = self.claims.popitem(last=False)
            if isinstance(key, tuple) and key[0] == "reply-token":
                self.reply_sources.pop(key[1], None)
        return now

    def issue(self, owner, banner, *, startable=True, reply_mode=False):
        now = self.prune()
        if len(self.requests) >= self.max_requests:
            return None
        token = secrets.token_urlsafe(18)
        if token in self.requests or token in self.reply_sources:
            return None
        self.requests[token] = _Request(owner, banner, now + self.ttl, startable, reply_mode)
        return token

    def lookup(self, token, owner):
        self.prune()
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return None
        req = self.requests.get(token)
        return req if req and req.owner == owner else None

    def claim(self, inline_id):
        now = self.prune()
        if inline_id in self.claims or len(self.claims) >= self.max_claims:
            return False
        # A claim outlives its issuing token (even if the edit/submit times out).
        self.claims[inline_id] = now + self.ttl
        return True

    def claim_reply(self, token, chat_id, message_id):
        now = self.prune()
        source, binding = ("reply", chat_id, message_id), ("reply-token", token)
        if (token not in self.requests or source in self.claims or binding in self.claims
                or len(self.claims) + 2 > self.max_claims):
            return False
        # Bind the token and exact real source atomically, before any API await.
        self.reply_sources[token] = source
        self.claims[source] = self.claims[binding] = now + self.ttl
        return True


def _store(context):
    data = context.application.bot_data
    if STORE_KEY not in data:
        data[STORE_KEY] = _Store()
    return data[STORE_KEY]


def _owner(event, allowed):
    user = getattr(event, "from_user", None)
    uid = getattr(user, "id", None)
    return uid if type(uid) is int and uid > 0 and not getattr(user, "is_bot", False) and allowed(uid) else None


def _inline_id(value):
    # Opaque Bot API string: never decode, normalize or derive a chat ID from it.
    return isinstance(value, str) and bool(value.strip()) and value == value.strip() and value.isprintable()


def _banner(query, extract, identify):
    link = extract(query.strip()) if isinstance(query, str) and query.strip() else None
    banner = identify(link) if link else None
    return banner if isinstance(banner, str) and banner.strip() else None


async def answer(update, context, *, allowed, extract, identify, label, reply_mode=True):
    """Answer an InlineQuery. allowed takes a user ID, never an Update or chat."""
    query = getattr(update, "inline_query", None)
    if query is None:
        return
    owner = _owner(query, allowed)
    banner = _banner(query.query, extract, identify) if owner is not None else None
    results = []
    if banner is not None:
        ready = reply_mode or _storage(context) is not None
        token = _store(context).issue(owner, banner, startable=ready, reply_mode=reply_mode)
        if token is not None:
            results.append(InlineQueryResultArticle(
                id=token, title=f"下载 Banner: {label(banner)[:40]}",
                description=("选择后回复此消息，显示下载进度和文件。机器人需已加入目标聊天。" if reply_mode
                             else "选择后原地显示进度；没有更新时点「启动下载」。" if ready else NO_STORAGE),
                input_message_content=(InputMessageContent(api_kwargs={"rich_message": {
                    "blocks": [
                        {"type": "heading", "text": ui.clean_plain(label(banner))[:180] or "Banner", "size": 3},
                        {"type": "paragraph", "text": ui.banner_url(banner)},
                        {"type": "buttons", "buttons": [
                            {"text": "下载说明", "callback_data": REPLY + token},
                            {"text": "查看 Banner", "url": ui.banner_url(banner)},
                        ]},
                    ], "skip_entity_detection": True,
                }}) if reply_mode else InputTextMessageContent(
                    QUEUED if ready else NO_STORAGE, parse_mode="HTML", disable_web_page_preview=True)),
                reply_markup=(None if reply_mode else InlineKeyboardMarkup([[
                    InlineKeyboardButton("启动下载", callback_data=START + token) if ready else _help_button(),
                    InlineKeyboardButton("查看 Banner", url=ui.banner_url(banner)),
                ]])),
            ))
    await query.answer(results, cache_time=0, is_personal=True)


def has_rich_source(message):
    # PTB 22.8 keeps the unrecognized Bot API field in api_kwargs.
    return isinstance(message, Message) and "rich_message" in message.api_kwargs


def _keys(value, required, optional=()):
    return (isinstance(value, Mapping) and len(value) <= len(required) + len(optional)
            and set(required) <= value.keys() and value.keys() <= set(required) | set(optional))


def _rich_reply_fields(message):
    """Accept only our small, flat source protocol, never arbitrary Rich JSON.

    Plain RichText strings bound the depth to blocks -> buttons -> scalar fields.
    In particular quotes, links, nested text, HTML and other block types cannot
    contribute a token or a Banner URL.
    """
    rich = message.api_kwargs.get("rich_message")
    if not _keys(rich, ("blocks",), ("is_rtl", "skip_entity_detection")):
        return None
    if "is_rtl" in rich and type(rich["is_rtl"]) is not bool:
        return None
    if "skip_entity_detection" in rich and rich["skip_entity_detection"] is not True:
        return None
    blocks = rich["blocks"]
    if not isinstance(blocks, (list, tuple)) or len(blocks) != 3:
        return None
    heading, paragraph, row = blocks
    if (not _keys(heading, ("type", "text", "size")) or heading["type"] != "heading"
            or type(heading["size"]) is not int or heading["size"] != 3
            or not isinstance(heading["text"], str) or not 1 <= len(heading["text"]) <= 180
            or not _keys(paragraph, ("type", "text")) or paragraph["type"] != "paragraph"
            or not isinstance(paragraph["text"], str) or not 1 <= len(paragraph["text"]) <= 2048
            or not _keys(row, ("type", "buttons"), ("align",)) or row["type"] != "buttons"
            or ("align" in row and row["align"] not in ("left", "center", "right"))):
        return None
    buttons = row["buttons"]
    if not isinstance(buttons, (list, tuple)) or len(buttons) != 2:
        return None
    help_button, banner_button = buttons
    if (not _keys(help_button, ("text", "callback_data"), ("style",))
            or help_button["text"] != "下载说明"
            or not _keys(banner_button, ("text", "url"), ("style",))
            or banner_button["text"] != "查看 Banner"):
        return None
    for button in buttons:
        if "style" in button and button["style"] not in ("danger", "success", "primary", "link"):
            return None
    data, url = help_button["callback_data"], banner_button["url"]
    if (not isinstance(data, str) or len(data) != len(REPLY) + 24 or not data.startswith(REPLY)
            or not TOKEN.fullmatch(data[len(REPLY):]) or not isinstance(url, str)
            or not 1 <= len(url) <= 2048):
        return None
    return data[len(REPLY):], paragraph["text"], url


class RichSourceFilter(filters.MessageFilter):
    """Only the current update.message may enter the Rich source handler."""

    def check_update(self, update):
        return (isinstance(update, Update) and update.message is not None
                and update.effective_message is update.message and self.filter(update.message))

    def filter(self, message):
        return has_rich_source(message) and _rich_reply_fields(message) is not None


RICH_SOURCE = RichSourceFilter(name="InlineRichSource")


def claim_reply_message(message, context, *, allowed, extract, identify):
    """Reserve only a real, owner-authenticated source Message; never infer its address."""
    if not isinstance(message, Message):
        return None
    owner = _owner(message, allowed)
    bot = message.get_bot()
    via, chat = message.via_bot, message.chat
    if (owner is None or via is None or type(via.id) is not int or via.id != bot.id or not via.is_bot
            or type(message.message_id) is not int or message.message_id <= 0
            or type(chat.id) is not int or chat.id == 0
            or chat.type not in ("private", "group", "supergroup")
            or (chat.type == "private" and chat.id != owner)
            or (chat.type in ("group", "supergroup") and chat.id >= 0)
            or (message.message_thread_id is not None and (
                type(message.message_thread_id) is not int or message.message_thread_id <= 0))
            or message.forward_origin is not None or message.is_automatic_forward
            or message.sender_chat is not None or message.caption not in (None, "")):
        return None
    rich_source = has_rich_source(message)
    if rich_source:
        fields = _rich_reply_fields(message)
        if (fields is None or message.text not in (None, "")
                or (message.reply_markup is not None and message.reply_markup.inline_keyboard)):
            return None
        token, body_url, button_url = fields
    else:
        # Short-lived compatibility for already issued text + keyboard results.
        if not isinstance(message.text, str) or not 1 <= len(message.text) <= 4096:
            return None
        markup = message.reply_markup
        rows = getattr(markup, "inline_keyboard", ())
        if len(rows) > 20 or sum(len(row) for row in rows) > 20:
            return None
        tokens = [button.callback_data[len(REPLY):]
                  for row in rows for button in row
                  if isinstance(button.callback_data, str) and button.callback_data.startswith(REPLY)]
        if len(tokens) != 1:
            return None
        token = tokens[0]
    store = _store(context)
    req = store.lookup(token, owner)
    if req is None or not req.reply_mode or not req.startable:
        return None
    if rich_source:
        if body_url != ui.banner_url(req.banner) or button_url != body_url:
            return None
    elif _banner(message.text, extract, identify) != req.banner:
        return None
    # Reserve before the first await, including unknown send outcomes and later replays.
    return req if store.claim_reply(token, chat.id, message.message_id) else None


def _storage(context):
    cid = context.application.bot_data.get("inline_storage_chat_id")
    return cid if type(cid) is int and cid < 0 else None


def _help_button():
    return InlineKeyboardButton("使用帮助", callback_data=DONE_HELP)


def _safe_markup(content, supplied):
    source = supplied if supplied is not None else keyboard(content)
    rows = []
    for row in getattr(source, "inline_keyboard", ()):
        safe = []
        for b in row:
            if b.url and b.url.startswith("https://bannergress.com/banner/"):
                safe.append(InlineKeyboardButton(b.text, url=b.url))
            elif b.callback_data in (REFRESH, CANCEL) and getattr(content, "progress", None) is not None:
                safe.append(InlineKeyboardButton(b.text, callback_data=b.callback_data))
            elif b.callback_data in (DONE_HELP, "card:cmd:start"):
                safe.append(_help_button())
        if safe:
            rows.append(safe)
    return InlineKeyboardMarkup(rows or [[_help_button()]])


class InlineEditUnconfirmed(RuntimeError):
    pass


def _field(value, name, default=None):
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, getattr(value, "api_kwargs", {}).get(name, default))


def _private_channel(chat, cid):
    return (type(_field(chat, "id")) is int and _field(chat, "id") == cid
            and _field(chat, "type") == "channel" and not _field(chat, "username")
            and not _field(chat, "active_usernames"))


def _file_id(value):
    # File IDs are opaque: only reject values that could be uploads or URLs.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,512}", value, re.ASCII) is not None


def _photo_ack(bot, result, cid, dimensions, known):
    if isinstance(result, Message):
        result = result.to_dict()
    if not isinstance(result, Mapping) or not _private_channel(result.get("chat"), cid):
        raise InlineEditUnconfirmed("Wrong private photo storage channel")
    mid = result.get("message_id")
    if type(mid) is not int or mid <= 0 or mid in known:
        raise InlineEditUnconfirmed("Invalid photo storage message ID")
    if result.get("has_protected_content") is not True or result.get("forward_origin") is not None:
        raise InlineEditUnconfirmed("Photo storage receipt is not protected or is forwarded")
    sender, author = result.get("sender_chat"), result.get("from")
    if sender is None and author is None:
        raise InlineEditUnconfirmed("Missing photo storage author")
    if sender is not None and (type(_field(sender, "id")) is not int
                              or _field(sender, "id") != cid or _field(sender, "type") != "channel"):
        raise InlineEditUnconfirmed("Wrong photo storage sender channel")
    if author is not None and (type(_field(author, "id")) is not int
                              or _field(author, "id") != bot.id or _field(author, "is_bot") is not True):
        raise InlineEditUnconfirmed("Wrong photo storage bot author")
    photos = result.get("photo")
    if not isinstance(photos, (list, tuple)) or not 1 <= len(photos) <= 20:
        raise InlineEditUnconfirmed("Missing photo storage sizes")
    selected = None
    for photo in photos:
        width, height = _field(photo, "width"), _field(photo, "height")
        if (type(width) is not int or type(height) is not int or not 0 < width <= dimensions[0]
                or not 0 < height <= dimensions[1] or not _file_id(_field(photo, "file_id"))
                or not _file_id(_field(photo, "file_unique_id"))):
            raise InlineEditUnconfirmed("Invalid stored photo metadata")
        if (width, height) == dimensions:
            selected = _field(photo, "file_id")
    if selected is None:
        raise InlineEditUnconfirmed("Stored photo dimensions do not match PNG")
    return mid, selected


async def _discard_photo(bot, cid, mid):
    try:
        if await bot.delete_message(chat_id=cid, message_id=mid) is not True:
            logger.warning("Temporary progress photo deletion was not confirmed")
    except Exception:
        logger.warning("Could not delete an acknowledged temporary progress photo")


class InlineStatus:
    """Edit one opaque inline ID; explicit private storage enables Rich PNG progress."""

    __slots__ = ("_bot", "_id", "_last", "_storage", "_photos", "_known", "_blocked", "_lock")
    PHOTO_CACHE_SIZE = 8

    def __init__(self, bot, inline_id, *, storage_chat_id=None):
        if not _inline_id(inline_id):
            raise ValueError("Missing inline message identifier")
        if storage_chat_id is not None and (type(storage_chat_id) is not int or storage_chat_id >= 0):
            raise ValueError("Inline progress requires an explicit negative storage chat ID")
        self._bot, self._id, self._last = bot, inline_id, None
        self._storage = storage_chat_id
        self._photos, self._known = OrderedDict(), OrderedDict()
        self._blocked, self._lock = False, asyncio.Lock()

    @property
    def inline_id(self):
        return self._id

    message_id = inline_id

    async def edit_text(self, content, **kwargs):
        # Never pass through addressing fields or caller-controlled API dictionaries.
        if set(kwargs) - {"parse_mode", "disable_web_page_preview", "reply_markup",
                          "read_timeout", "write_timeout", "connect_timeout", "pool_timeout"}:
            raise TypeError("Unsupported inline edit option")
        if kwargs.pop("parse_mode", "HTML") != "HTML":
            raise ValueError("Inline progress uses HTML")
        markup = _safe_markup(content, kwargs.pop("reply_markup", None))
        if self._storage is not None:
            async with self._lock:
                return await self._rich_edit(content, markup)
        kwargs.setdefault("disable_web_page_preview", True)
        payload = dict(text=str(content), inline_message_id=self._id, parse_mode="HTML", reply_markup=markup, **kwargs)
        # Text-only inline edits use the same serialization discipline as Rich
        # edits. Otherwise overlapping requests can commit a stale refresh
        # snapshot even though Telegram applied the other edit last.
        async with self._lock:
            self._last = None
            await self._edit(payload, refresh=False)
            self._last = payload
            return True

    async def _rich_edit(self, content, markup):
        if self._blocked:
            raise InlineEditUnconfirmed("Inline progress outcome unknown; do not replay")
        self._last = None
        active = getattr(content, "progress", None) is not None
        actions = []
        for row in markup.inline_keyboard:
            for button in row:
                if active:
                    if button.callback_data == CANCEL and not actions:
                        actions.append({"text": button.text, "data": CANCEL})
                elif button.url:
                    actions.append({"text": button.text, "url": button.url})
                elif button.callback_data:
                    actions.append({"text": button.text, "data": button.callback_data})
        rich, png = pv.rich_payload(content, actions)
        rich = deepcopy(rich)  # The renderer and refresh snapshots must not share mutation.
        dimensions = None
        if active:
            if (not isinstance(png, bytes) or not 24 <= len(png) <= 10 * 1024 * 1024
                    or png[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"):
                raise ValueError("Expected progress PNG bytes")
            dimensions = (int.from_bytes(png[16:20], "big"), int.from_bytes(png[20:24], "big"))
            if not all(0 < n <= 10000 for n in dimensions):
                raise ValueError("Invalid progress PNG dimensions")
            if rich.get("media") != [{"id": "progress_bar", "media": {
                    "type": "photo", "media": "attach://progress_bar"}}]:
                raise ValueError("Unexpected progress photo slot")
        elif png is not None or rich.get("media") or "tg://photo" in rich.get("html", ""):
            raise ValueError("Static inline status must not contain media")
        if not _private_channel(await self._bot.get_chat(chat_id=self._storage), self._storage):
            raise ValueError("Configured storage is not the requested private channel")
        owned, confirmed = None, False
        try:
            if png is not None:
                digest = sha256(png).digest()
                fid = self._photos.get(digest)
                if fid is None:
                    # Set before the request: an unknown upload must never be replayed.
                    self._blocked = True
                    receipt = await self._bot.send_photo(
                        chat_id=self._storage, photo=InputFile(png, filename="progress.png"),
                        protect_content=True, disable_notification=True,
                        read_timeout=30, write_timeout=30, connect_timeout=15, pool_timeout=15)
                    owned, fid = _photo_ack(self._bot, receipt, self._storage, dimensions, self._known)
                    self._known[owned] = None
                    if len(self._known) > self.PHOTO_CACHE_SIZE:
                        self._known.popitem(last=False)
                    self._photos[digest] = fid
                    if len(self._photos) > self.PHOTO_CACHE_SIZE:
                        self._photos.popitem(last=False)
                    self._blocked = False
                self._photos.move_to_end(digest)
                rich["media"][0]["media"]["media"] = fid
            payload = {"inline_message_id": self._id, "rich_message": rich,
                       "reply_markup": {"inline_keyboard": []}}
            self._blocked = True
            await self._edit(payload, refresh=False)
            # Commit the ACK before cleanup yields, including cancellation during cleanup.
            self._last, self._blocked, confirmed = payload, False, True
            return True
        finally:
            if owned is not None:
                cleanup = asyncio.create_task(_discard_photo(self._bot, self._storage, owned))
                cancelled = False
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                cleanup.result()
                if cancelled and not confirmed:
                    raise asyncio.CancelledError

    async def _edit(self, payload, *, refresh):
        try:
            ack = (await rich_call(self._bot, "editMessageText", deepcopy(payload)) if self._storage is not None
                   else await self._bot.edit_message_text(**payload))
        except BadRequest as exc:
            reason = str(exc).casefold().removeprefix("bad request: ")
            if refresh and reason.partition(":")[0].rstrip(".") == "message is not modified":
                return True
            raise
        if ack is not True:
            raise InlineEditUnconfirmed("Inline edit did not return True")
        return True

    async def refresh(self):
        if self._storage is None:
            async with self._lock:
                if self._last is None:
                    return False
                payload, self._last = self._last, None
                await self._edit(payload, refresh=True)
                self._last = payload
                return True
        async with self._lock:
            if self._last is None or self._blocked:
                return False
            payload, self._last, self._blocked = self._last, None, True
            await self._edit(payload, refresh=True)
            self._last, self._blocked = payload, False
            return True


async def _ack(click, text, *, alert=True):
    if click is not None:
        try:
            await click.answer(text=text, show_alert=alert, cache_time=0)
        except (TelegramError, TimeoutError) as exc:
            # A toast is not a receipt for an edit or a download. Never answer twice.
            logger.info("Inline callback acknowledgement unavailable: %s", type(exc).__name__)


async def _submit(job, context):
    manager = context.application.bot_data["download_manager"]
    _, created = manager.submit(job)
    return created


async def _start(event, context, token, *, chosen, allowed, extract, identify, label, enqueue):
    click = None if chosen else event
    owner = _owner(event, allowed)
    req = _store(context).lookup(token, owner) if owner is not None else None
    if req is not None and req.reply_mode:
        return await _ack(click, REPLY_HELP)
    mid = getattr(event, "inline_message_id", None)
    if owner is None or not _inline_id(mid) or (not chosen and getattr(event, "message", None) is not None):
        return await _ack(click, "无权限或无有效的 Inline 原消息。")
    store = _store(context)
    req = store.lookup(token, owner)
    if req is None or (chosen and req.banner != _banner(event.query, extract, identify)):
        return await _ack(click, "此请求无效、已过期，或不属于你。")
    manager = context.application.bot_data.get("download_manager")
    if (manager is not None and manager.find_inline(mid) is not None) or not store.claim(mid):
        return await _ack(click, "此条已处理或暂不能启动，不会重复入队。")
    # No await before validation and reservation. The claim is never rolled back,
    # even on cancellation, a non-True response, or an ambiguous submit outcome.
    await _ack(click, "正在确认这条原消息。", alert=False)
    if not allowed(owner) or store.lookup(token, owner) is not req:
        return
    cid = _storage(context)
    status = InlineStatus(context.bot, mid, storage_chat_id=cid if req.startable else None)
    try:
        if cid is None or not req.startable:
            await status.edit_text(NO_STORAGE)
            return
        if enqueue is _submit and (manager is None or manager.closing):
            await status.edit_text("下载服务暂不可用，任务未入队。")
            return
        await status.edit_text(ui.queued(label(req.banner), req.banner))
        if not allowed(owner):
            await status.edit_text("下载权限已变更，任务未入队。")
            return
        if _storage(context) != cid:
            await status.edit_text(NO_STORAGE if _storage(context) is None else "储存配置已变更，任务未入队。")
            return
        job = DownloadJob(chat_id=None, owner_id=owner, inline_message_id=mid, banner_id=req.banner,
                          banner_url=ui.banner_url(req.banner), status_message=status, storage_chat_id=cid)
        try:
            accepted = await enqueue(job, context)
        except QueueFull:
            await status.edit_text("下载队列已满，任务未入队。请稍后重新选择。")
            return
        if accepted is not True:
            # A duplicate or an ill-formed custom receipt is not permission to
            # overwrite an existing worker's status (possibly already a ZIP).
            logger.warning("Inline queue did not acknowledge a new job")
    except Exception as exc:
        logger.warning("Inline start not confirmed; no retry: %s", type(exc).__name__)


def _owned_job(manager, owner, mid):
    job = manager.find_inline(mid) if manager is not None else None
    if (job is None or job.chat_id is not None or job.owner_id != owner or job.inline_message_id != mid
            or getattr(job.status_message, "inline_id", None) != mid or job.status_message.message_id != mid
            or job.state not in ("queued", "running") or job.cancel_event.is_set()
            or job.delivery_complete or job.status_sealed or job.upload_started):
        return None
    return job


async def _operate(click, context, *, allowed, label):
    owner, mid = _owner(click, allowed), getattr(click, "inline_message_id", None)
    if owner is None or not _inline_id(mid) or getattr(click, "message", None) is not None:
        return await _ack(click, "无权限或无有效的 Inline 原消息。")
    data = click.data
    if data == DONE_HELP:
        # The ZIP can outlive both the queue entry and the process. Never edit it.
        return await _ack(click, HELP)
    if data not in (REFRESH, CANCEL):
        return await _ack(click, "不支持此 Inline 操作。")
    manager = context.application.bot_data.get("download_manager")
    job = _owned_job(manager, owner, mid)
    if job is None:
        return await _ack(click, "无可操作的本人任务；交付中的消息不会被改写。")
    await _ack(click, "正在刷新。" if data == REFRESH else "正在确认取消。", alert=False)
    async with job.status_lock:
        if (not allowed(owner) or context.application.bot_data.get("download_manager") is not manager
                or _owned_job(manager, owner, mid) is not job):
            return
        try:
            if data == REFRESH:
                await job.status_message.refresh()
            else:
                selected = manager.cancel(None, owner, inline_message_id=mid, banner_id=job.banner_id, admin=False)
                if any(item is job for item in selected):
                    await job.status_message.edit_text(ui.cancelled(label(job.banner_id), job.banner_id))
        except Exception as exc:
            logger.warning("Inline control not confirmed; no retry: %s", type(exc).__name__)


class _InlineCallbackHandler(CallbackQueryHandler):
    def check_update(self, update):
        if not super().check_update(update):
            return False
        q = update.callback_query
        if not isinstance(q.data, str):
            return False
        # Our private namespace never falls through. Ordinary chat card callbacks
        # must stay with main's handler in the same PTB group.
        return q.data.startswith("inl:") or (q.data.startswith("card:") and (
            q.inline_message_id is not None or q.message is None or getattr(q.message, "via_bot", None) is not None))


def make_inline_handlers(*, allowed, extract, identify, label, enqueue=None):
    """Return (chosen, callback); register before ^card: in its group. No poller.

    allowed(uid) must check live user/admin ACL. All four helpers are synchronous.
    Optional async enqueue(job, context) returns True only for a newly submitted
    job. The default delegates to bot_data['download_manager'].submit(job).
    """
    hooks = dict(allowed=allowed, extract=extract, identify=identify, label=label,
                 enqueue=_submit if enqueue is None else enqueue)

    async def chosen(update, context):
        event = update.chosen_inline_result
        if event is not None:
            await _start(event, context, event.result_id, chosen=True, **hooks)

    async def callback(update, context):
        click = update.callback_query
        if click is None:
            return
        if isinstance(click.data, str) and click.data.startswith(REPLY):
            owner = _owner(click, allowed)
            req = _store(context).lookup(click.data[len(REPLY):], owner) if owner is not None else None
            await _ack(click, REPLY_HELP if req is not None and req.reply_mode
                       else "此下载说明已过期，请重新输入 Banner 链接选择结果。")
        elif isinstance(click.data, str) and click.data.startswith(START):
            await _start(click, context, click.data[len(START):], chosen=False, **hooks)
        else:
            await _operate(click, context, allowed=allowed, label=label)

    return ChosenInlineResultHandler(chosen, pattern=TOKEN), _InlineCallbackHandler(callback)
