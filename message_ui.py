"""Button-first Telegram cards with safe plain-HTML fallback content.

Card is deliberately a str subclass, so existing HTML send/edit/caption code
can migrate gradually while newer transports consume its actions and progress.
This module has no Telegram, configuration, file or network dependency.
"""

from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
import math
import re
from urllib.parse import quote, urlsplit


COMMAND_LABELS = {
    "applygroup": "申请群组使用", "applychannel": "申请频道使用", "mychats": "我的申请", "stats": "审批与运行统计", "search": "查询申请",
    "history": "我的下载记录", "dismiss": "取消输入",
    "start": "使用帮助", "help": "使用帮助", "version": "当前版本", "admin": "权限管理", "list": "查看名单",
    "cancel": "取消下载", "refresh": "刷新状态", "adduser": "添加用户", "deluser": "删除用户",
    "addgroup": "添加群组", "delgroup": "删除群组", "addchannel": "添加频道",
    "delchannel": "删除频道", "addadmin": "添加管理员", "deladmin": "删除管理员",
    "approve_all": "批量批准", "reject_all": "批量拒绝", "clear_history": "清理历史", "review_note": "审批备注",
}
_EMOJI = re.compile(
    r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF"
    r"\U0001F1E0-\U0001F1FF\uFE0F\u200D]+"
)
_PATH = re.compile(r"[/\\][\w.\-]+[/\\][\w.\-/\\]+")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_COMMAND = re.compile(r"(?<![\w/])/(" + "|".join(sorted(COMMAND_LABELS, key=len, reverse=True)) + r")(?!\w)")


class Card(str):
    """Safe fallback HTML plus transport-independent button/state metadata."""

    def __new__(cls, value, *, actions=(), progress=None, prefer_rich=False, rich_html=None):
        item = super().__new__(cls, value)
        item.actions = [dict(action) for action in actions]
        item.progress = dict(progress) if progress is not None else None
        item.prefer_rich = bool(prefer_rich)
        item.rich_html = rich_html
        return item


def clean_plain(value) -> str:
    """Keep the existing no-emoji/no-server-path display policy."""
    value = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL.sub("", _PATH.sub("[path]", _EMOJI.sub("", value))).strip()


def _clip(value: str, limit: int) -> str:
    limit = max(0, int(limit))
    if not limit:
        return ""
    encoded = value.encode("utf-16-le", errors="replace")
    if len(encoded) <= limit * 2:
        return value
    return encoded[:max(0, limit - 1) * 2].decode("utf-16-le", errors="ignore").rstrip() + "…"


def text(value, limit=1000) -> str:
    return escape(_clip(clean_plain(value), limit), quote=True)


def command(name, label=None, *, row=None) -> dict:
    if name not in COMMAND_LABELS:
        raise ValueError("Unknown card command")
    return {"text": clean_plain(label or COMMAND_LABELS[name]), "command": name,
            **({"row": row} if row is not None else {})}


def action_rows(actions):
    """Only adjacent actions with an explicit equal row share a button row."""
    rows = []
    previous = None
    for action in actions:
        row = action.get("row")
        if rows and row is not None and row == previous:
            rows[-1].append(action)
        else:
            rows.append([action])
        previous = row
    return rows


def _deduplicate(actions):
    result, seen = [], set()
    for action in actions:
        key = (action.get("command"), action.get("url"), action.get("callback_data"))
        if key not in seen:
            seen.add(key)
            result.append(dict(action))
    return result


def _button_target(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.hostname:
            return True
        return bool(parsed.scheme == "tg" and parsed.netloc == "user"
                    and re.fullmatch(r"id=[1-9][0-9]*", parsed.query))
    except ValueError:
        return False


class _LinksToButtons(HTMLParser):
    """Extract trusted-template anchors without reparsing escaped external text."""

    def __init__(self, source):
        super().__init__(convert_charrefs=False)
        self.parts, self.actions, self.anchor = [], [], None
        self.feed(source)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.anchor = {"url": dict(attrs).get("href", ""), "labels": []}
        else:
            self.parts.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag == "a":
            if self.anchor is not None and _button_target(self.anchor["url"]):
                label = "".join(self.anchor["labels"]).strip() or "打开链接"
                self.actions.append({"text": clean_plain(label), "url": self.anchor["url"]})
            self.anchor = None
        else:
            self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        self.parts.append(data)
        if self.anchor is not None:
            self.anchor["labels"].append(data)

    def handle_entityref(self, name):
        self.parts.append(f"&{name};")
        if self.anchor is not None:
            from html import unescape
            self.anchor["labels"].append(unescape(f"&{name};"))

    def handle_charref(self, name):
        self.parts.append(f"&#{name};")
        if self.anchor is not None:
            from html import unescape
            self.anchor["labels"].append(unescape(f"&#{name};"))


def _extract_actions(html):
    parser = _LinksToButtons(str(html))
    actions = list(getattr(html, "actions", ())) + parser.actions

    def replace_command(match):
        name = match.group(1)
        actions.append(command(name))
        return COMMAND_LABELS[name]

    return _COMMAND.sub(replace_command, "".join(parser.parts)), actions


def card(title, body="", hint="", actions=(), progress=None, prefer_rich=False) -> Card:
    """Body must be trusted template HTML, never unescaped external input."""
    body, discovered = _extract_actions(body)
    hint_html, hint_actions = _extract_actions(text(hint, 400))
    parts = [f"<b>{text(title, 80)}</b>"]
    if body:
        parts.append(body)
    if hint_html:
        parts.append(f"<i>{hint_html}</i>")
    return Card("\n\n".join(parts), actions=_deduplicate([*actions, *discovered, *hint_actions]),
                progress=progress, prefer_rich=prefer_rich)


def notice(title, detail="", hint="", actions=None, *, prefer_rich=False) -> Card:
    body = f"<blockquote>{text(detail, 1600)}</blockquote>" if detail else ""
    return card(title, body, hint, actions=[command("help")] if actions is None else actions,
                prefer_rich=prefer_rich)


def _banner_label(title):
    return _clip(" ".join(clean_plain(title).split()) or "Banner", 180)


def banner_url(banner_id):
    # URL targets use the original ID, never display-sanitized HTML.
    return "https://bannergress.com/banner/" + quote(str(banner_id), safe="")


def banner(title, banner_id) -> Card:
    return Card(f"<b>{escape(_banner_label(title), quote=True)}</b>",
                actions=[{"text": "查看 Banner", "url": banner_url(banner_id)}])


def _percent(percent):
    try:
        percent = float(percent)
    except (ValueError, TypeError, OverflowError):
        percent = 0.0
    return max(0.0, min(100.0, percent)) if math.isfinite(percent) else 0.0


def stage_percent(percent):
    """Format for display only; the caller owns the underlying progress value."""
    return f"{_percent(percent):.1f}".removesuffix(".0")


def stage_line(percent, status):
    return f"{status or '处理中'} · {stage_percent(percent)}%"


def progress_metric(value, limit):
    value = _clip(" ".join(clean_plain(value or "").split()), limit)
    return "" if value in {"—", "–", "-", "--", "计算中", "未知"} else value


def _progress_state(percent, status, eta="", title="", *, speed="", detail=""):
    return {"percent": _percent(percent), "status": _clip(" ".join(clean_plain(status or "").split()), 80),
            "eta": progress_metric(eta, 80), "speed": progress_metric(speed, 40),
            "detail": _clip(clean_plain(detail or ""), 160), "banner": _banner_label(title) if title else ""}


def _progress_html(state):
    lines = [f"<b>{escape(stage_line(state['percent'], state['status']))}</b>"]
    if state["detail"]:
        lines.append(escape(state["detail"]))
    if state["speed"]:
        lines.append("下载速度：" + escape(state["speed"]))
    if state["eta"]:
        lines.append("预计剩余：" + escape(state["eta"]))
    return "\n".join(lines)


def progress(percent, status, eta="") -> Card:
    state = _progress_state(percent, status, eta)
    return Card(_progress_html(state), progress=state)


def _download_actions(banner_id):
    return [{"text": "查看 Banner", "url": banner_url(banner_id)},
            command("refresh"), command("cancel")]


def queued(title, banner_id) -> Card:
    state = _progress_state(0, "排队中", title=title)
    return card("任务已接收", str(banner(title, banner_id)) + "\n\n" + _progress_html(state),
                actions=_download_actions(banner_id), progress=state)


def download_progress(title, banner_id, percent, status, eta="", *, speed="", filename="", detail="") -> Card:
    value = _progress_state(percent, status, eta, title, speed=speed, detail=detail)
    value["filename"] = _clip(clean_plain(filename), 180)
    return card(
        "Banner 下载",
        str(banner(title, banner_id)) + "\n\n" + _progress_html(value),
        actions=_download_actions(banner_id),
        progress=value,
    )


def task_notice(heading, detail, title, banner_id, hint="") -> Card:
    return card(
        heading,
        str(banner(title, banner_id)) + f"\n\n<blockquote>{text(detail, 1600)}</blockquote>",
        hint,
        actions=[{"text": "查看 Banner", "url": banner_url(banner_id)}, command("start")],
    )


def cancelled(title, banner_id, upload_started=False) -> Card:
    return task_notice(
        "已请求取消" if upload_started else "任务已取消",
        "文件可能已发送，请先检查当前对话。" if upload_started else "已停止此任务。",
        title, banner_id,
        "需要重试时，请重新发送链接",
    )


def file_size(size) -> str:
    size = max(0, int(size))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def download_caption(title, banner_id, image_count, missing_images, size,
                     part_index=1, part_total=1) -> Card:
    image_count, missing_images = int(image_count), int(missing_images)
    part_index, part_total = int(part_index), int(part_total)
    if part_total < 1 or not 1 <= part_index <= part_total:
        raise ValueError("Invalid upload part number")
    details = (f"整项任务图片：<code>{image_count}</code> 张\n"
               f"{'本包' if part_total > 1 else '文件'}：<code>ZIP · {file_size(size)}</code>")
    if part_total == 1:
        details = f"<b>{stage_line(100, '任务进度')}</b>\n" + details
    else:
        details = f"分包：<code>第 {part_index}/{part_total} 包</code>\n" + details
        details += "\n\n<blockquote>每个 ZIP 可独立解压；请收齐所有分包获取完整下载内容。</blockquote>"
    if missing_images:
        details += (f"\n\n<blockquote>整项任务有 {missing_images} 张图片未能获取。"
                    "已保留成功下载的图片及任务描述。</blockquote>")
    return card(
        "部分下载完成" if missing_images else "下载完成",
        str(banner(title, banner_id)) + "\n\n" + details,
        actions=[{"text": "查看 Banner", "url": banner_url(banner_id)}, command("start")],
    )


def history_page(records, *, page, anchor, has_more) -> Card:
    """Keep one numbered action per finished request, including in classic fallback."""
    if not records:
        return notice('我的下载记录', '还没有下载记录。发送 Banner 链接后，可以在这里再次获取 ZIP。',
                      actions=[command('start', '返回主面板')], prefer_rich=True)

    title = f'我的下载记录 · 第 {page + 1} 页'
    rich = [f'<h3>{title}</h3><table striped compact>',
            '<tr><th>序号</th><th>Banner</th><th>请求时间</th><th>结果</th></tr>']
    plain = [f'<b>{title}</b>']
    actions = []
    labels = {'queued': '处理中', 'completed': '完成', 'cancelled': '已取消', 'failed': '失败',
              'interrupted': '已中断', 'unconfirmed': '送达未确认'}
    for number, record in enumerate(records, 1):
        status = record['status']
        label = labels.get(status, '未知')
        if status == 'completed':
            if record['missing_images']:
                label = '部分完成'
            elif record['cache_hit']:
                label = '已复用'
        display = _clip(clean_plain(record['title'] or record['banner_id']), 36)
        name = text(display, 36)
        url = escape(banner_url(record['banner_id']), quote=True)
        rich_name = f'<a href="{url}">{name}</a>' if len(url) <= 256 else name
        stamp = int(record['requested_at'])
        fallback = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        date = f'<tg-time unix="{stamp}" format="dt">{fallback}</tg-time>'
        rich.append(f'<tr><td>{number}</td><td>{rich_name}</td><td>{date}</td><td>{label}</td></tr>')
        plain.append(f'<b>{number}.</b> {name}\n{fallback} · {label}')
        if status != 'queued':
            action = '再次获取' if status == 'completed' else '重试'
            actions.append({'text': f'{number} · {action}', 'row': f'item-{len(actions) // 2}',
                            'callback_data': f"card:history:get:{record['id']}"})
    hint = '按序号选择任务，ZIP 会发到当前私聊。' if actions else '任务正在处理中，请稍后刷新。'
    if any(row['status'] in ('interrupted', 'unconfirmed') for row in records):
        hint += ' 送达未确认或中断的任务，请先检查原对话再重试。'
    rich.append(f'</table><p>{hint}</p>')
    plain.append(hint)
    if page:
        actions.append({'text': '上一页', 'row': 'pages',
                        'callback_data': f'card:history:page:{page - 1}:{anchor}'})
    actions.append(command('history', '回到最新' if page else '刷新', row='pages'))
    if has_more:
        actions.append({'text': '下一页', 'row': 'pages',
                        'callback_data': f'card:history:page:{page + 1}:{anchor}'})
    actions.append(command('start', '返回主面板'))
    return Card('\n\n'.join(plain), actions=actions, prefer_rich=True, rich_html=''.join(rich))


def welcome(*, is_admin=False, private=False) -> Card:
    actions = [
        {"text": "OpenBanners", "url": "https://openbanners.org", "row": "sources"},
        {"text": "Bannergress", "url": "https://bannergress.com", "row": "sources"},
        command("help"),
        command("version"),
    ]
    if private:
        actions.insert(1 + 1, command('history'))
        actions.extend([command('applygroup', row='chats'), command('applychannel', row='chats'), command('mychats')])
    if is_admin:
        actions.append(command("admin"))
    return card(
        "Banner 下载助手",
        "把 Banner 页面链接复制并发送给机器人，即可下载 ZIP 压缩包。\n\n"
        "<b>支持来源 · 点按打开</b>",
        actions=actions, prefer_rich=True,
    )


def user_help(*, show_home=True) -> Card:
    # Keep literal slash commands visible; card() normally converts them to actions.
    return Card(
        "<b>使用帮助</b>\n\n"
        "<b>开始下载</b>\n"
        "1. 打开 OpenBanners 或 Bannergress，进入想下载的 Banner 页面。\n"
        "2. 复制页面的完整链接，发送给机器人。\n"
        "3. 等待排队、下载、压缩和上传；完成后在当前对话接收 ZIP。\n\n"
        "<b>首次使用</b>\n"
        "私聊发送 <code>/start</code> 提交使用申请，等待管理员审核。"
        "审核结果会在私聊通知；获批后重新发送 Banner 链接即可。"
        "等待审核期间也能查看本帮助。\n\n"
        "<b>进度与文件</b>\n"
        "进度卡会持续更新，可点按取消按钮；同一个 Banner 正在处理时无需重复提交。"
        "完成后打开 ZIP 解压；如果收到多个 ZIP，请全部保存，每个包都可独立解压。"
        "如有图片未能获取，完成消息会说明。\n\n"
        "<b>再次获取 ZIP</b>\n"
        "私聊发送 <code>/history</code>，或在主面板打开“我的下载记录”，按序号点“再次获取”或“重试”。"
        "机器人会保存你的下载记录。完整 ZIP 在 7 天内可直接复用，缓存不可用时会重新下载。\n\n"
        "<b>群组和频道</b>\n"
        "在私聊点按“申请群组使用”或“申请频道使用”，选择你管理的对象并确认提交。"
        "个人权限待审时也可申请。发送 <code>/mychats</code> 可查看审核结果。"
        "群组需添加机器人，并允许它读取相关消息、发送文字、图片和文件。"
        "频道需将机器人设为管理员并允许发布消息，再由 Bot 管理员开通相应使用权限。"
        "群组 Inline：已获个人使用权限的用户输入机器人用户名、空格和 Banner 链接，"
        "选中结果；机器人收到消息后会在当前群组回复进度和文件。"
        "请在机器人已加入且能够接收消息的群组使用 Inline。\n\n"
        "<b>随时打开帮助</b>\n"
        "<code>/help</code>：查看本说明，也可从聊天输入框旁的命令菜单打开。\n"
        "<code>/start</code>：打开主面板；首次使用时提交申请。\n"
        "<code>/cancel</code>：取消你在当前对话中的下载任务。\n"
        "<code>/version</code>：查看当前版本。",
        actions=[*([command("start", "返回主面板")] if show_home else []),
                 {"text": "OpenBanners", "url": "https://openbanners.org", "row": "sources"},
                 {"text": "Bannergress", "url": "https://bannergress.com", "row": "sources"}],
        prefer_rich=True,
    )


def admin_help() -> Card:
    return card(
        "权限管理",
        "使用消息内按钮查看或维护访问名单。个人申请审核、搜索和统计可在私聊中使用对应管理员命令。\n\n"
        "<blockquote>选择操作后，在五分钟内发送 Telegram 数字 ID；群组和频道 ID 可为负数。</blockquote>",
        actions=[command("list"),
                 *[command(name, row=kind) for kind, names in [
                     ("users", ("adduser", "deluser")), ("groups", ("addgroup", "delgroup")),
                     ("channels", ("addchannel", "delchannel")), ("admins", ("addadmin", "deladmin"))]
                   for name in names], command("start", "返回")],
        prefer_rich=True,
    )


def allowlist_index(groups) -> Card:
    """Private admin menu for bounded, per-category identity lists."""
    labels = {"users": "用户", "groups": "群组", "channels": "频道", "admins": "管理员"}
    actions = [
        {"text": f"{labels[key]} · {len(ids)}", "callback_data": f"card:list:{key}:0"}
        for key, ids, _kind in groups
    ]
    return card(
        "访问名单",
        "选择名单类别查看资料。用户 ID 可点按打开 Telegram 用户；公开群组和频道可点按打开链接。",
        "私有群组没有可由数字 ID 推导出的公开链接。",
        actions=[*actions, command("admin", "返回")], prefer_rich=True,
    )


def _identity_label(entry, limit=220):
    """Clip optional display names without ever clipping the numeric ID suffix."""
    value = " ".join(str(entry.get("label", "")).split())
    ident = str(entry.get("id", ""))
    if ident and value.endswith(ident) and utf16_length(value) > limit:
        suffix = " · " + ident if value.endswith(" · " + ident) else ident
        return _clip(value[:len(value) - len(suffix)], max(1, limit - utf16_length(suffix))) + suffix
    return _clip(value, limit)


def utf16_length(value):
    return len(value.encode("utf-16-le", errors="replace")) // 2


def allowlist_page(label, entries, page, *, kind, total=None, page_size=3) -> Card:
    """Render already-paginated entries while computing navigation from full total."""
    page = max(0, int(page))
    if type(page_size) is not int or page_size < 1:
        raise ValueError("page_size must be positive")
    total = len(entries) if total is None else max(0, int(total))
    pages = max(1, (total + page_size - 1) // page_size)
    if page >= pages:
        raise ValueError("page outside allowlist")
    if len(entries) > page_size:
        raise ValueError("entries must contain only one page")
    lines = []
    for entry in entries:
        label_html = text(_identity_label(entry), 220)
        url = entry.get("url")
        # Only emit links that satisfy the same scheme/host policy used for
        # discovered actions.  Entries normally come from IdentityDirectory,
        # but keeping this boundary defensive prevents a malformed cache or
        # future caller from injecting javascript/data links into rich HTML.
        safe_url = url if isinstance(url, str) and _button_target(url) else None
        lines.append(f'<a href="{escape(safe_url, quote=True)}">{label_html}</a>'
                     if safe_url else f"<code>{label_html}</code>")
    body = f"第 {page + 1}/{pages} 页 · 共 {total} 项\n\n" + ("\n".join(lines) if lines else "暂无")
    actions = [{"text": clean_plain(_identity_label(entry)), "url": entry["url"]}
               for entry in entries if entry.get("url") and _button_target(entry["url"])]
    if page > 0:
        actions.append({"text": "上一页", "callback_data": f"card:list:{kind}:{page - 1}", "row": "pages"})
    if page + 1 < pages:
        actions.append({"text": "下一页", "callback_data": f"card:list:{kind}:{page + 1}", "row": "pages"})
    actions.append(command("list", "返回"))
    return card(f"访问名单 · {label}", body, actions=actions, prefer_rich=True)
