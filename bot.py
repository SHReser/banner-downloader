#!/usr/bin/env python3
"""
Banner 任务图下载 Telegram Bot（版本见 BOT_VERSION）

功能：
- 私聊 / 频道 / 群组 发送 openbanners / bannergress 链接即可下载
- 群组 Inline：选择后在当前群发送 zip
- 进度条显示下载百分比 + 当前状态 + 预计剩余时间
- Banner title 显示时去掉 -xxxx 后缀
- 管理员可动态增删用户 / 频道 / 群组名单
- 所有发往 Telegram 的文本不含 emoji、不含服务器路径
"""

import asyncio
from collections import deque
import math
import os
import json
import logging
import re
import shutil
import stat
import tempfile
import time
from functools import partial
from pathlib import Path
from types import SimpleNamespace

from telegram import (
    Update,
    Message,
    MessageEntity,
    BotCommand,
    BotCommandScopeDefault,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    MenuButtonCommands,
    User,
    Chat,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    InlineQueryHandler,
    TypeHandler,
    filters,
    ContextTypes,
    ExtBot,
)

from downloader import (
    download_banner, extract_banner_id, clean_title, sanitize_filename,
    DownloadCancelled, DownloadError, DownloadTimeout,
)
from task_queue import DownloadJob, DownloadManager, QueueFull
from access_requests import AccessRequests
from chat_applications import ChatApplications
from admin_requests import ReviewDesk
from upload_parts import prepare_uploads, UploadPreparationError, UploadPreparationCancelled
from identity_directory import IdentityDirectory
import message_ui as ui
import message_cards as cards
import document_delivery
import bundle_message
import rich_delivery
import inline_protocol
import runtime_support
from usage_history import HISTORY_PAGE_SIZE, UsageHistory, db_call

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

BOT_VERSION = "0.5.0"

STATE_DIR = Path(os.environ.get("BANNER_BOT_STATE_DIR", str(Path(__file__).parent)))
CONFIG_PATH = Path(os.environ.get("BANNER_BOT_CONFIG", str(STATE_DIR / "config.json")))
HEALTH_PATH = Path(os.environ.get("BANNER_BOT_HEALTH_PATH", str(STATE_DIR / "health.json")))


def _write_health_marker() -> None:
    try:
        with open("/proc/self/stat", "r", encoding="ascii") as source:
            fields = source.read(4096).rsplit(")", 1)[1].split()
            start_ticks = int(fields[19])
    except (OSError, ValueError, IndexError, UnicodeError):
        logger.warning("Health marker process identity unavailable")
        return
    payload = {"pid": os.getpid(), "start_ticks": start_ticks, "poll": time.time(), "version": BOT_VERSION}
    try:
        HEALTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".health-", dir=HEALTH_PATH.parent)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, separators=(",", ":"), allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, HEALTH_PATH)
        finally:
            if os.path.exists(name):
                try:
                    os.unlink(name)
                except OSError:
                    pass
    except OSError:
        logger.warning("Health marker update failed")
TOKEN_FILE_ENV = "TELEGRAM_BOT_TOKEN_FILE"
TOKEN_ENV = "TELEGRAM_BOT_TOKEN"


def _id_list(cfg: dict, key: str) -> list[int]:
    value = cfg.get(key, [])
    if (not isinstance(value, list)
            or any(type(item) is not int for item in value)):
        raise RuntimeError(f"Invalid {key} configuration")
    if key in {"allowed_user_ids", "admin_user_ids"}:
        valid = all(item > 0 for item in value)
    else:
        valid = all(item != 0 for item in value)
    if not valid:
        raise RuntimeError(f"Invalid {key} configuration")
    return value

def load_config() -> dict:
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Unable to load bot configuration: {type(exc).__name__}") from None
    if not isinstance(cfg, dict):
        raise RuntimeError("Bot configuration must be a JSON object")
    for key in ("allowed_user_ids", "allowed_channel_ids", "allowed_group_ids", "admin_user_ids"):
        _id_list(cfg, key)
    return cfg


def _read_bot_token(cfg: dict) -> str:
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        return token
    token_path = Path(os.environ.get(TOKEN_FILE_ENV, "/run/secrets/telegram_bot_token"))
    try:
        info = token_path.stat()
    except FileNotFoundError:
        info = None
    except OSError as exc:
        raise RuntimeError(f"Unable to read {TOKEN_FILE_ENV}: {type(exc).__name__}") from None
    if info is not None:
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError(f"{TOKEN_FILE_ENV} must be a regular file")
        if info.st_mode & 0o077:
            raise RuntimeError(f"{TOKEN_FILE_ENV} must not be group/world readable")
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise RuntimeError(f"Unable to read {TOKEN_FILE_ENV}: {type(exc).__name__}") from None
        if token:
            return token
    if cfg.get("bot_token"):
        raise RuntimeError("bot_token must be moved to TELEGRAM_BOT_TOKEN or TELEGRAM_BOT_TOKEN_FILE")
    raise RuntimeError("Missing Telegram bot token secret")

def save_config(cfg: dict) -> None:
    fd, name = tempfile.mkstemp(prefix=".config-", dir=CONFIG_PATH.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            payload = dict(cfg)
            payload.pop("bot_token", None)
            json.dump(payload, f, indent=2, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, CONFIG_PATH)
        try:
            directory_fd = os.open(CONFIG_PATH.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            # The replacement is already durable at the file level. Keep the
            # in-memory allowlist in sync when directory fsync is unavailable.
            logger.warning("Configuration directory sync failed")
    finally:
        if os.path.exists(name):
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning("Unable to remove temporary configuration file")

cfg = load_config()
BOT_TOKEN = _read_bot_token(cfg)
ALLOWED_USER_IDS = set(_id_list(cfg, "allowed_user_ids"))
ALLOWED_CHANNEL_IDS = set(_id_list(cfg, "allowed_channel_ids"))
ALLOWED_GROUP_IDS = set(_id_list(cfg, "allowed_group_ids"))
ADMIN_USER_IDS = set(_id_list(cfg, "admin_user_ids"))

# Inline 选择后发到对话里的标记前缀
DOWNLOAD_PREFIX = "#banner_download"

# 链接后缀模式：https://...-xxxx  (xxxx 为字母和数字)
LINK_SUFFIX_RE = re.compile(
    r"https://[^\s<>\"'，。！？；：、（）【】《》?#]*?-[A-Za-z0-9]{4}(?![A-Za-z0-9_/-])"
)
BANNER_ID_RE = re.compile(
    r"(?<![\w:%.-])[\w]+(?:-[\w]+)*?-[A-Za-z0-9]{4}(?![\w/-])"
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)


class HealthExtBot(ExtBot):
    """Emit one fixed health marker after Telegram accepts a polling request."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._health_poll_marker_emitted = False

    async def _do_post(self, endpoint, data, **kwargs):
        metrics = getattr(self, '_runtime_metrics', None)
        if metrics is not None:
            metrics.api['calls'] += 1
        try:
            return await super()._do_post(endpoint, data, **kwargs)
        except Exception:
            if metrics is not None:
                metrics.api['errors'] += 1
            raise

    async def get_updates(self, *args, **kwargs):
        updates = await super().get_updates(*args, **kwargs)
        _write_health_marker()
        if not self._health_poll_marker_emitted:
            logger.info("BANNER_POLL_OK")
            self._health_poll_marker_emitted = True
        return updates

# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------

def display_banner_name(banner_id: str) -> str:
    return strip_sensitive(clean_title(banner_id).replace("-", " ")).strip() or "Banner"


def strip_sensitive(text: str) -> str:
    """清洗纯文本；不能用于已经构造好的 HTML。"""
    return ui.clean_plain(text)

def extract_link(text: str) -> str | None:
    """截取消息中的 HTTPS Banner 链接，或不带协议的 Banner ID。

    在最后的四位字母数字后缀处截断，忽略后面的标点、说明或查询参数。
    优先使用完整 HTTPS 链接；没有链接时才识别独立的 Banner ID。
    """
    if not text:
        return None
    match = LINK_SUFFIX_RE.search(text)
    if match:
        return match.group(0)
    # 含协议但格式无效时，不把 URL 中的片段误认为独立 ID。
    without_urls = re.sub(r"[A-Za-z][A-Za-z0-9+.-]*://\S+", " ", text)
    match = BANNER_ID_RE.search(without_urls)
    return match.group(0) if match else None


def extract_message_link(message: Message) -> str | None:
    """读取正文和媒体说明中的实际链接目标，再回退到可见文本。"""
    entity_types = [MessageEntity.URL, MessageEntity.TEXT_LINK]
    for parsed_entities in (
        message.parse_entities(types=entity_types),
        message.parse_caption_entities(types=entity_types),
    ):
        for entity, visible_text in parsed_entities.items():
            candidate = entity.url if entity.type == MessageEntity.TEXT_LINK else visible_text
            link = extract_link(candidate or "")
            if link:
                return link
    return extract_link(message.text or message.caption or "")


def is_allowed(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat

    if user and user.id in ADMIN_USER_IDS:
        return True

    if chat and chat.type == "private":
        return bool(user and user.id in ALLOWED_USER_IDS)

    if chat and chat.id in ALLOWED_CHANNEL_IDS:
        return True

    if chat and chat.id in ALLOWED_GROUP_IDS:
        return True

    if user and user.id in ALLOWED_USER_IDS:
        return True

    return False

def is_admin(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id in ADMIN_USER_IDS)

async def reply_html(message, text: str):
    if isinstance(message, cards.CardMessage):
        return await message.reply_text(text)
    if hasattr(message, "get_bot") and getattr(message, "chat", None):
        return await cards.send(message.get_bot(), message.chat.id, text,
                                chat_type=message.chat.type,
                                reply_to_message_id=message.message_id,
                                message_thread_id=getattr(message, "message_thread_id", None))
    return await message.reply_text(text, parse_mode="HTML", disable_web_page_preview=True,
                                    reply_markup=cards.keyboard(text))


async def navigation_reply(update, context, content):
    """Commands open a card; button navigation edits its existing message only."""
    message = update.effective_message
    if getattr(update, "callback_query", None) is None:
        return await reply_html(message, content)
    try:
        if isinstance(message, cards.CardMessage):
            return await message.edit_text(content)
        metadata = getattr(message, "api_kwargs", {}) or {}
        return await cards.edit(
            context.bot, update.effective_chat.id, message.message_id, content,
            is_widget=bool(metadata.get("widget") or getattr(message, "widget", None)),
            is_rich=bool(metadata.get("rich_message") or getattr(message, "rich_message", None)))
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def safe_edit(message, text: str) -> bool:
    try:
        if isinstance(message, cards.CardMessage) or isinstance(getattr(message, 'inline_id', None), str):
            await asyncio.wait_for(message.edit_text(text), 5)
        else:
            await asyncio.wait_for(message.edit_text(text, parse_mode="HTML", disable_web_page_preview=True,
                                                     reply_markup=cards.keyboard(text)), 5)
        return True
    except Exception:
        return False

async def safe_delete(message) -> bool:
    return await document_delivery.delete_message(message)


async def edit_job_status(job, content=None, *, refresh=False):
    async with job.status_lock:
        if job.delivery_complete or job.status_sealed:
            return False
        if not refresh and getattr(content, "progress", None) is None:
            return await safe_edit(job.status_message, content)
        try:
            message = job.status_message
            if refresh:
                result = await asyncio.wait_for(message.refresh(), 5)
            elif isinstance(message, cards.CardMessage) or isinstance(getattr(message, 'inline_id', None), str):
                result = await asyncio.wait_for(message.edit_text(content), 5)
            else:
                result = await asyncio.wait_for(message.edit_text(content, parse_mode="HTML", disable_web_page_preview=True,
                                                                  reply_markup=cards.keyboard(content)), 5)
            if result is False:
                raise cards.ProgressRenderUnconfirmed("Progress operation was not confirmed")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Reserve the failed state before any notification await. Never replay
            # an unknown edit or let a queued refresh failure reach the downloader.
            job.status_sealed = True
            job.cancel_event.set()
            job.progress_error = exc
            logger.warning("BANNER_PROGRESS_STOP error=%s", type(exc).__name__)
            if isinstance(exc, cards.ProgressRenderRejected) and job.chat_id is not None:
                job.progress_failure_notified = True
                try:
                    await asyncio.wait_for(cards.progress_failure(
                        message.get_bot(), job.chat_id, exc.reason,
                        reply_to_message_id=job.reply_to_message_id,
                        message_thread_id=job.message_thread_id,
                        started=getattr(job, "progress_started", False)), 5)
                except asyncio.CancelledError:
                    raise
                except Exception as notice_exc:
                    # A failed or ambiguous failure notification is never replayed.
                    logger.warning("BANNER_PROGRESS_NOTICE error=%s", type(notice_exc).__name__)
            raise


def own_inline_marker(message):
    via = getattr(message, 'via_bot', None)
    return (via is not None and via.is_bot and type(via.id) is int
            and hasattr(message, 'get_bot') and via.id == message.get_bot().id)


def cancel_card(job):
    if job.total_parts > 1:
        detail = f"已确认发送 {job.sent_parts}/{job.total_parts} 个分包；请检查当前对话，正在上传的分包也可能已送达。"
    else:
        detail = "文件可能已发送，请先检查当前对话。" if job.upload_started else "已停止此任务。"
    return ui.task_notice("已请求取消" if job.upload_started else "任务已取消", detail,
                          display_banner_name(job.banner_id), job.banner_id)

# ---------------------------------------------------------------------------
# 进度条
# ---------------------------------------------------------------------------

def render_progress(percent: float, status: str, eta: str = "") -> str:
    """生成 Telegram HTML 进度摘要。percent: 0-100。"""
    return ui.progress(percent, status, eta)

def format_eta(seconds: float) -> str:
    if seconds < 0 or seconds == float("inf"):
        return "计算中"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds} 秒"
    m, s = divmod(seconds, 60)
    if m < 60:
        return f"{m} 分 {s} 秒"
    h, m = divmod(m, 60)
    return f"{h} 小时 {m} 分"

# ---------------------------------------------------------------------------
# 核心下载流程
# ---------------------------------------------------------------------------

async def process_download(bot, job: DownloadJob, *, history: UsageHistory | None = None) -> None:
    """Run one job; keep its directory until its download thread has stopped."""
    job.progress_started = True
    work_dir = None
    loop = asyncio.get_running_loop()
    state = {"percent": 0.0, "status": "解析中", "download_start": None,
             "transfer_bytes": 0, "transfer_time": None, "speed": "", "filename": "", "detail": ""}
    download_future = push_task = last_text = None
    transitions = deque()
    publish_lock = asyncio.Lock()
    changed = asyncio.Event()
    stop_requested = False
    order = ("解析中", "下载中", "压缩中", "分包中", "上传中")

    def advance(label, value, detail=""):
        if job.cancel_event.is_set() or not math.isfinite(value) or order.index(label) < order.index(state['status']):
            return
        if label != state['status']:
            transitions.append(progress_text())  # retain the last real value of even a very short stage
            changed.set()
        state.update(status=label, percent=max(state['percent'], min(value, 99.0)), detail=detail)
        if label == "下载中" and state['download_start'] is None:
            state['download_start'] = time.monotonic()

    def apply_progress(percent, status):
        if status == '解析中':
            advance(status, min(10.0, float(percent)))
        elif status == '下载中':
            advance(status, min(85.0, max(10.0, float(percent))))
        elif status in ('打包中', '压缩中'):
            advance('压缩中', 85.0 + 0.8 * min(10.0, max(0.0, float(percent) - 88.0)))
        elif status == '完成':
            advance('压缩中', 93.0)  # local ZIP only; not Telegram delivery

    def progress_callback(percent, status):
        loop.call_soon_threadsafe(apply_progress, percent, status)

    def apply_transfer(total_bytes):
        now = time.monotonic()
        previous_time = state["transfer_time"]
        previous_bytes = state["transfer_bytes"]
        state["transfer_bytes"] = max(previous_bytes, int(total_bytes))
        state["transfer_time"] = now
        job.transfer_bytes = state['transfer_bytes']
        if state['download_start'] is not None:
            job.transfer_seconds = max(0.0, now - state['download_start'])
        if (previous_time is not None and now > previous_time
                and state["transfer_bytes"] > previous_bytes):
            rate = (state["transfer_bytes"] - previous_bytes) / (now - previous_time)
            if rate >= 1024 * 1024:
                state["speed"] = f"{rate / (1024 * 1024):.1f} MB/s"
            elif rate >= 1024:
                state["speed"] = f"{rate / 1024:.1f} KB/s"
            else:
                state["speed"] = f"{rate:.0f} B/s"

    def transfer_callback(total_bytes):
        loop.call_soon_threadsafe(apply_transfer, total_bytes)

    def progress_text():
        eta = ""
        percent = state["percent"]
        if state["status"] == "下载中" and state["download_start"] is not None and 10.0 < percent < 85.0:
            elapsed = time.monotonic() - state["download_start"]
            eta = format_eta(elapsed * (85.0 - percent) / (percent - 10.0))
        return ui.download_progress(display_banner_name(job.banner_id), job.banner_id,
                                    percent, state['status'], eta, detail=state['detail'],
                                    speed=(state['speed'] if state['status'] == '下载中' else ''),
                                    filename=(state["filename"] or
                                              (sanitize_filename(' '.join(clean_title(job.banner_id).replace('-', ' ').split())) or "banner")
                                              + ".zip"))

    async def publish():
        nonlocal last_text
        async with publish_lock:
            while True:
                if getattr(job, "progress_error", None) is not None:
                    raise job.progress_error
                historical = bool(transitions)
                text = transitions.popleft() if historical else progress_text()
                if text != last_text and await edit_job_status(job, text):
                    last_text = text
                if getattr(job, "progress_error", None) is not None:
                    raise job.progress_error
                if not historical:
                    return

    job.publish_progress = publish

    def delivery_hint():
        if job.total_parts > 1:
            return f"已确认发送 {job.sent_parts}/{job.total_parts} 个分包；请检查当前对话，正在上传的分包也可能已送达。"
        return "文件可能已发送，请先检查当前对话。" if job.upload_started else ""

    async def push_progress():
        while not stop_requested and not job.cancel_event.is_set():
            try:
                await asyncio.wait_for(changed.wait(), runtime_support.interval(max(job.size_hint or 0, state['transfer_bytes'])))
            except TimeoutError:
                pass
            changed.clear()
            if not stop_requested and not job.cancel_event.is_set():
                try:
                    await publish()
                except Exception:
                    if getattr(job, "progress_error", None) is None:
                        raise
                    return

    async def stop_progress():
        nonlocal push_task, stop_requested
        stop_requested = True
        changed.set()
        task, push_task = push_task, None
        if task is not None:
            cancelled = False
            try:
                await asyncio.wait_for(asyncio.shield(task), 5)
            except asyncio.CancelledError:
                cancelled = True
                task.cancel()
            except asyncio.TimeoutError:
                logger.warning("Progress task did not stop before deadline")
                task.cancel()
            except Exception:
                pass
            if not task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(task), 1)
                except asyncio.CancelledError:
                    cancelled = True
                except (asyncio.TimeoutError, Exception):
                    pass
            # Consume the task once; later cleanup calls must not await it again.
            if not task.cancelled():
                task.result()
            if cancelled:
                raise asyncio.CancelledError

    async def finish_delivery():
        await stop_progress()
        # Never address the acknowledged file message with a cleanup or status edit.
        if job.inline_message_id is None and job.delivery_message_id != job.status_message.message_id:
            async with job.status_lock:
                if not await safe_delete(job.status_message):
                    logger.warning("Delivery confirmed; progress cleanup unconfirmed")
                    await safe_edit(job.status_message, ui.card(
                        "文件已送达", "进度消息未能自动移除，可以手动删除这条进度消息。"))
        marker = job.pending_inline_marker
        if marker is not None and marker.message_id not in (job.delivery_message_id, job.status_message.message_id):
            if not await safe_delete(marker):
                logger.warning("Delivery confirmed; inline marker cleanup unconfirmed")

    async def download_and_upload():
        nonlocal work_dir, push_task, download_future
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        await publish()
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        work_dir = Path(tempfile.mkdtemp(prefix='job-', dir=runtime_support.work_root()))
        push_task = asyncio.create_task(push_progress())
        download_future = loop.run_in_executor(
            None,
            partial(download_banner, job.banner_url, work_dir,
                    progress_callback=progress_callback,
                    cancel_event=job.cancel_event, timeout_seconds=600,
                    transfer_callback=transfer_callback),
        )
        result = await asyncio.shield(download_future)
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        advance('压缩中', 93.0)
        if result.zip_path.stat().st_size > 48 * 1024 * 1024:
            advance('分包中', 93.0)
        await publish()
        # Reuse a small archive; split larger archives by ZIP entries in a worker.
        # The worker is awaited even after cancellation before work_dir is removed.
        download_future = loop.run_in_executor(
            None, partial(prepare_uploads, result.zip_path, cancel_event=job.cancel_event))
        bundle = await asyncio.shield(download_future)
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        job.total_parts = len(bundle.paths)
        display_title = ' '.join((result.title.strip() or clean_title(result.banner_id) or "Banner").replace('-', ' ').split())
        job.result_title = display_title
        job.image_count, job.missing_images = result.image_count, result.missing_images
        if not 1 <= job.total_parts <= 50:
            raise UploadPreparationError("无法在一条消息内交付：一条 Rich 消息最多容纳 50 个分包；未上传任何文件。")
        async def upload_progress(confirmed, total):
            if job.cancel_event.is_set() and not job.delivery_complete:
                raise DownloadCancelled()
            if not (total == job.total_parts and 0 <= confirmed <= total):
                raise ValueError('Unexpected upload count')
            state['filename'] = bundle.paths[min(confirmed, total - 1)].name
            detail = (f'已暂存 {confirmed}/{total} 包' if job.inline_message_id is not None
                      else f'已确认 {confirmed}/{total} 包') if total > 1 else ''
            advance('上传中', 94.0 + 5.0 * confirmed / total, detail)
            await publish()

        await upload_progress(0, job.total_parts)
        await stop_progress()
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        await rich_delivery.deliver(bot, job, bundle.paths, title=display_title,
                                    image_count=result.image_count, missing_images=result.missing_images,
                                    storage_chat_id=job.storage_chat_id, on_upload=upload_progress)

    try:
        if job.cancel_event.is_set():
            raise DownloadCancelled()
        entry = await db_call(history.get_cache, job.banner_id) if history is not None else None
        if entry is not None:
            try:
                await rich_delivery.deliver_cached(bot, job, entry)
            except rich_delivery.CachedFileUnavailable:
                await db_call(history.delete_cache, job.banner_id, created_at=entry['created_at'])
                entry = None
            else:
                job.cache_hit = True
                job.result_title = entry['title']
                job.image_count, job.missing_images = entry['image_count'], entry['missing_images']
        if entry is None:
            await download_and_upload()
        if not job.delivery_complete:
            raise RuntimeError('No final file acknowledgement')
        # Only fresh, complete downloads start a new TTL. A hit never extends it.
        if (history is not None and not job.cache_hit and job.missing_images == 0
                and len(job.cache_parts) == job.total_parts):
            await db_call(history.save_cache, banner_id=job.banner_id, title=job.result_title,
                          image_count=job.image_count, missing_images=0, parts=job.cache_parts)
        cleanup = asyncio.create_task(finish_delivery())
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
    except asyncio.CancelledError:
        job.delivery_unconfirmed = job.upload_started and not job.delivery_complete
        job.cancel_event.set()
        await stop_progress()
        await edit_job_status(job, cancel_card(job))
        raise
    except (DownloadCancelled, UploadPreparationCancelled):
        job.delivery_unconfirmed = job.upload_started and not job.delivery_complete
        job.cancel_event.set()
        await stop_progress()
        await edit_job_status(job, cancel_card(job))
    except (DownloadError, DownloadTimeout, UploadPreparationError) as exc:
        await stop_progress()
        await edit_job_status(job, ui.task_notice(
            "下载超时" if isinstance(exc, DownloadTimeout) else "下载失败",
            (strip_sensitive(str(exc)) or "下载失败，请稍后重试") + ("\n" + delivery_hint() if job.upload_started else ""),
            display_banner_name(job.banner_id), job.banner_id, "请稍后重新发送链接重试"))
    except asyncio.TimeoutError:
        job.delivery_unconfirmed = job.upload_started and not job.delivery_complete
        await stop_progress()
        await edit_job_status(job, ui.task_notice(
            "上传超时", delivery_hint() + "\n请先检查已收到的文件，再决定是否重试。",
            display_banner_name(job.banner_id), job.banner_id))
    except Exception as exc:
        job.delivery_unconfirmed = (job.upload_started and not job.delivery_complete
                                    and not isinstance(exc, BadRequest))
        # Transport errors may include sensitive URLs; never log their payload.
        logger.error("处理失败: %s", type(exc).__name__)
        await stop_progress()
        await edit_job_status(job, ui.task_notice(
            "发送未完成" if job.upload_started else "处理失败",
            "暂时无法完成此任务，请稍后重试。" + ("\n" + delivery_hint() if job.upload_started else ""),
            display_banner_name(job.banner_id), job.banner_id))
    finally:
        if download_future is not None and not download_future.done():
            job.cancel_event.set()
        await stop_progress()
        # shield keeps cancellation of this coroutine from abandoning the thread.
        late_work_dir = None
        if download_future is not None and not download_future.done():
            try:
                await asyncio.wait_for(asyncio.shield(download_future), 5)
            except asyncio.CancelledError:
                job.delivery_unconfirmed = True
                late_work_dir = work_dir
            except asyncio.TimeoutError:
                job.delivery_unconfirmed = True
                late_work_dir = work_dir
                logger.warning("Download worker did not stop before shutdown deadline")
            except Exception:
                pass
            if late_work_dir is not None:
                work_dir = None
                def reap_late_work(future, path=late_work_dir):
                    try:
                        future.result()
                    except BaseException:
                        pass
                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(asyncio.to_thread(shutil.rmtree, path, ignore_errors=True))
                    except RuntimeError:
                        shutil.rmtree(path, ignore_errors=True)
                download_future.add_done_callback(reap_late_work)
        if download_future is not None and download_future.done() and not download_future.cancelled():
                # Consume cancellation/error results without masking the original outcome.
                try:
                    download_future.result()
                except Exception:
                    pass
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)


def grant_requested_user(user_id: int) -> None:
    # Publish the permission in memory only after the atomic disk write succeeds.
    _persist_lists(allowed_user_ids=ALLOWED_USER_IDS | {user_id})


def grant_requested_chat(kind: str, chat_id: int) -> None:
    target = ALLOWED_GROUP_IDS if kind == 'group' else ALLOWED_CHANNEL_IDS
    key = 'allowed_group_ids' if kind == 'group' else 'allowed_channel_ids'
    _persist_lists(**{key: target | {chat_id}})


async def approval_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await context.application.bot_data["access_requests"].callback(update, context)


async def apply_group_command(update, context):
    await context.application.bot_data['chat_applications'].picker(update, context, 'group')


async def apply_channel_command(update, context):
    await context.application.bot_data['chat_applications'].picker(update, context, 'channel')


async def chat_application_command(update, context, kind=None):
    apps = context.application.bot_data['chat_applications']
    if kind is None:
        name = (update.effective_message.text or '').split()[0].lstrip('/').split('@', 1)[0]
        kind = {'applygroup': 'group', 'applychannel': 'channel'}.get(name)
    if kind:
        await apps.picker(update, context, kind)
    else:
        await apps.mine(update, context)


def _private_history_user(update):
    user, chat = update.effective_user, update.effective_chat
    if (user and chat and chat.type == 'private' and chat.id == user.id
            and update.effective_message is not None and is_allowed(update)):
        return user.id
    return None


async def history_command(update, context, *, page=0, anchor=0):
    uid = _private_history_user(update)
    if uid is None:
        return
    data = context.application.bot_data
    data.get('pending_admin_commands', {}).pop((uid, uid), None)
    history = data['download_manager'].history
    result = await db_call(history.list_user, uid, offset=page * HISTORY_PAGE_SIZE, anchor=anchor)
    if _private_history_user(update) != uid:
        return
    if result is None:
        await reply_html(update.effective_message, ui.notice('暂时无法读取下载记录', '请稍后重试。'))
        return
    records, more = result
    if not records and page:
        await reply_html(update.effective_message, ui.notice('此页已失效', '请重新打开下载记录。',
                         actions=[ui.command('history')], prefer_rich=True))
        return
    if records and not anchor:
        anchor = records[0]['id']
    await navigation_reply(update, context, ui.history_page(records, page=page, anchor=anchor, has_more=more))


def _history_button(message, bot_id, data):
    """Only accept a button actually present on this bot's current private message."""
    if not isinstance(message, Message) or not message.from_user or message.from_user.id != bot_id:
        return False
    if message.forward_origin is not None or message.via_bot is not None:
        return False
    keyboard = getattr(message.reply_markup, 'inline_keyboard', ())
    if any(button.callback_data == data for row in keyboard for button in row):
        return True
    rich = (message.to_dict().get('rich_message')
            or (getattr(message, 'api_kwargs', {}) or {}).get('rich_message') or {})
    return any(isinstance(block, dict) and block.get('type') == 'buttons'
               and any(isinstance(button, dict) and button.get('callback_data') == data
                       for button in block.get('buttons', ()))
               for block in rich.get('blocks', ()))


async def history_action(update, context, data):
    uid = _private_history_user(update)
    message = update.effective_message
    if uid is None or not _history_button(message, context.bot.id, data):
        return
    if data == 'card:cmd:history':
        return await history_command(update, context)
    paging = re.fullmatch(r'card:history:page:([0-9]{1,9}):([1-9][0-9]{0,18})', data)
    if paging:
        page, anchor = map(int, paging.groups())
        if anchor < 2**63:
            await history_command(update, context, page=page, anchor=anchor)
        return
    get = re.fullmatch(r'card:history:get:([1-9][0-9]{0,18})', data)
    if not get or int(get[1]) >= 2**63:
        return
    history = context.application.bot_data['download_manager'].history
    record = await db_call(history.get_user_request, int(get[1]), uid)
    if _private_history_user(update) != uid:
        return
    if not record or record['status'] == 'queued':
        await reply_html(message, ui.notice('这条记录暂不可用', '请刷新下载记录后重试。',
                         actions=[ui.command('history')], prefer_rich=True))
        return
    banner_id = record['banner_id']
    await enqueue_banner(update, context, banner_id, ui.banner_url(banner_id), source='history')


async def chat_shared_update(update, context):
    await context.application.bot_data['chat_applications'].shared(update, context)


async def chat_application_callback(update, context):
    await context.application.bot_data['chat_applications'].callback(update, context)


async def review_callback(update, context):
    await context.application.bot_data['review_desk'].confirm(update, context)


async def admin_review_command(update, context):
    name = update.effective_message.text.split()[0].lstrip('/').split('@', 1)[0]
    await context.application.bot_data['review_desk'].command(update, context, name)


def _status_job(context, chat_id, message_id):
    manager = context.application.bot_data.get("download_manager")
    if manager:
        return next((job for job in manager.jobs.values()
                     if job.chat_id == chat_id and job.status_message.message_id == message_id), None)
    return None


async def dispatch_card_action(update, context, data):
    """Buttons reuse the existing command authorization and persistent approvals."""
    if update.effective_chat is None or update.effective_user is None:
        return
    if data.startswith('card:cmd:') and data.rsplit(':', 1)[-1] in {'applygroup', 'applychannel', 'mychats'}:
        name = data.rsplit(':', 1)[-1]
        if name == 'mychats':
            await context.application.bot_data['chat_applications'].mine(update, context)
        else:
            await context.application.bot_data['chat_applications'].picker(
                update, context, 'group' if name == 'applygroup' else 'channel')
        return
    if not is_allowed(update):
        if data == "card:cmd:start":
            await start(update, context)
        elif data == "card:cmd:help":
            await help_command(update, context)
        return
    if data == 'card:cmd:history' or data.startswith('card:history:'):
        await history_action(update, context, data)
        return
    parts = data.split(":")
    if parts[:2] == ["card", "list"]:
        if len(parts) != 4:
            return
        kind, page = parts[2:]
        context.application.bot_data.get("pending_admin_commands", {}).pop(
            (update.effective_chat.id, update.effective_user.id), None)
        await show_allowlist_page(update, context, kind, page)
        return
    if len(parts) != 3 or parts[0] != "card":
        return
    scope, name = parts[1:]
    if (scope, name) == ("done", "start"):
        # Open help only on an explicit tap; never navigate over a delivered file.
        await reply_html(update.effective_message, ui.user_help())
        return
    if scope == "job":
        job = _status_job(context, update.effective_chat.id, update.effective_message.message_id)
        if job is None:
            await reply_html(update.effective_message, ui.notice("任务已结束", "此任务已结束或服务已重启。"))
            return
        if not is_admin(update) and job.owner_id != update.effective_user.id:
            return
        if job.delivery_complete:
            return
        if name == "refresh":
            if job.status_sealed:
                return
            try:
                if getattr(job, 'publish_progress', None) is not None:
                    await job.publish_progress()
                elif hasattr(job.status_message, 'refresh'):
                    await edit_job_status(job, refresh=True)
            except Exception:
                if getattr(job, "progress_error", None) is None:
                    raise
            return
        if name == "cancel":
            manager = context.application.bot_data["download_manager"]
            selected = manager.cancel(job.chat_id, update.effective_user.id, admin=is_admin(update), banner_id=job.banner_id)
            if any(item is job for item in selected):
                await edit_job_status(job, cancel_card(job))
        return
    if scope == 'cmd' and name in {'stats', 'search', 'approve_all', 'reject_all', 'clear_history', 'review_note'}:
        if is_admin(update):
            context.args = []
            await context.application.bot_data['review_desk'].command(update, context, name)
        return
    if scope != "cmd" or name not in ui.COMMAND_LABELS:
        return
    key = (update.effective_chat.id, update.effective_user.id)
    pending = context.application.bot_data.setdefault("pending_admin_commands", {})
    if name == "dismiss":
        pending.pop(key, None)
        if is_admin(update):
            await admin(update, context)
        return
    modify_names = {"adduser", "deluser", "addgroup", "delgroup", "addchannel", "delchannel", "addadmin", "deladmin"}
    if name in modify_names:
        if not is_admin(update):
            return
        pending[key] = (name, time.monotonic() + 300)
        await navigation_reply(update, context, ui.notice(
            ui.COMMAND_LABELS[name], "请发送对应的 Telegram 数字 ID。此操作将在五分钟后过期。",
            actions=[ui.command("dismiss", "返回")], prefer_rich=True))
        return
    if name not in modify_names:
        pending.pop(key, None)
    handlers = {"start": start, "help": help_command, "version": bot_version, "admin": admin,
                "list": list_lists, "cancel": cancel_download, "mychats": chat_application_command,
                "applygroup": apply_group_command, "applychannel": apply_channel_command}
    handler = handlers.get(name)
    if handler:
        context.args = []
        await handler(update, context)


async def handle_admin_input(update, context):
    user, chat = update.effective_user, update.effective_chat
    if user is None or chat is None:
        return False
    pending = context.application.bot_data.get("pending_admin_commands", {})
    key = (chat.id, user.id)
    selected = pending.get(key)
    if not selected:
        return False
    if not is_admin(update) or selected[1] < time.monotonic():
        pending.pop(key, None)
        return False
    value = (update.effective_message.text or "").strip()
    if not re.fullmatch(r"-?[0-9]+", value):
        await reply_html(update.effective_message, ui.notice(
            "请输入数字 ID", "只需发送 Telegram 数字 ID；群组和频道 ID 可以为负数。",
            actions=[ui.command("dismiss")]))
        return True
    pending.pop(key, None)
    context.args = [value]
    await globals()[selected[0]](update, context)
    return True


async def card_callback(update, context):
    query = update.callback_query
    await query.answer()
    await dispatch_card_action(update, context, query.data)


async def capture_identities(update, context):
    directory = context.application.bot_data.get("identity_directory")
    if directory is None:
        return
    users = ALLOWED_USER_IDS | ADMIN_USER_IDS
    chats = users | ALLOWED_GROUP_IDS | ALLOWED_CHANNEL_IDS
    directory.remember_update(update, users, chats)


async def widget_update(update, context):
    raw = update.api_kwargs.get("widget_query")
    if not isinstance(raw, dict):
        return
    query_id, data = raw.get("id"), raw.get("data")
    actor, chat = raw.get("from", {}), raw.get("chat", {})
    if (not isinstance(query_id, str) or not query_id or not isinstance(data, str)
            or not 0 < len(data.encode("utf-8")) <= 64
            or not isinstance(actor, dict) or not isinstance(chat, dict)
            or chat.get("type") != "private" or type(actor.get("id")) is not int
            or actor["id"] <= 0 or actor["id"] != chat.get("id")
            or type(raw.get("message_id")) is not int or raw["message_id"] <= 0
            or not isinstance(raw.get("type"), dict) or raw["type"].get("type") != "data"):
        if isinstance(query_id, str):
            await cards.answer_widget(context.bot, query_id, "此操作无效，请重新打开卡片。", ok=False)
        return
    if not (data.startswith("card:") or data.startswith("access:") or data.startswith("chatapp:")):
        await cards.answer_widget(context.bot, query_id, "未知操作。", ok=False)
        return
    # Acknowledge before disk/network work, within Telegram's 15-second budget.
    await cards.answer_widget(context.bot, query_id, "已收到操作，正在处理。")
    try:
        user = User.de_json(actor, context.bot)
        directory = context.application.bot_data.get("identity_directory")
        if directory is not None and user.id in ALLOWED_USER_IDS | ADMIN_USER_IDS:
            directory.remember_user(user)
            directory.save()
        source = cards.CardMessage(context.bot, chat["id"], raw["message_id"], ui.notice("操作"), is_widget=True)
        async def answered(**kwargs):
            return None
        query = SimpleNamespace(data=data, from_user=user, message=source, answer=answered)
        adapted = SimpleNamespace(effective_user=user, effective_chat=Chat.de_json(chat, context.bot),
                                  effective_message=source, callback_query=query)
        if data.startswith("access:"):
            await approval_callback(adapted, context)
        elif data.startswith('chatapp:'):
            await chat_application_callback(adapted, context)
        else:
            await dispatch_card_action(adapted, context, data)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("Widget action failed")
        try:
            await context.bot.send_message(chat_id=chat["id"], text="操作未完成，请重新打开卡片后重试。")
        except Exception:
            logger.warning("Unable to report widget failure")


async def recover_access_requests(application) -> None:
    while True:
        await asyncio.sleep(60)
        for name in ("access_requests", "chat_applications"):
            try:
                await application.bot_data[name].recover(application.bot)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("%s recovery pass failed", name)


async def initialize_command_menu(application) -> None:
    commands = [
        BotCommand("start", "打开主面板或申请使用"),
        BotCommand("help", "查看使用说明"),
        BotCommand("cancel", "取消当前对话中的下载"),
        BotCommand("version", "查看当前版本"),
    ]
    private_commands = [*commands, *(BotCommand(name, ui.COMMAND_LABELS[name]) for name in
                        ('applygroup', 'applychannel', 'mychats', 'history'))]
    for scope, selected in ((BotCommandScopeDefault(), commands),
                             (BotCommandScopeAllPrivateChats(), private_commands),
                             (BotCommandScopeAllGroupChats(), commands)):
        await application.bot.set_my_commands(selected, scope=scope)
    if ADMIN_USER_IDS:
        admin_commands = [*private_commands, *(BotCommand(name, ui.COMMAND_LABELS[name]) for name in
                          ('stats', 'search', 'approve_all', 'reject_all', 'clear_history', 'review_note'))]
        for admin_id in sorted(ADMIN_USER_IDS):
            try:
                await application.bot.set_my_commands(admin_commands, scope=BotCommandScopeChat(admin_id))
            except Exception as exc:
                logger.warning('Admin command menu update failed: %s', type(exc).__name__)
    await application.bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    logger.info("BANNER_COMMAND_MENU_OK")


async def initialize_jobs(application) -> None:
    await initialize_command_menu(application)
    dest = cfg.get('inline_storage_chat_id')
    application.bot_data['inline_storage_chat_id'] = dest if type(dest) is int and dest < 0 else None
    application.bot_data["identity_directory"] = IdentityDirectory(
        CONFIG_PATH.parent / "identity_cache.json")

    # Telegram file IDs are valid only for the bot that received them.
    history = UsageHistory(CONFIG_PATH.with_name(f'usage_history-{application.bot.id}.sqlite3'))
    await asyncio.to_thread(history.initialize)

    async def processor(job):
        await process_download(application.bot, job, history=history)

    concurrency, capacity = runtime_support.limits(cfg)
    manager = DownloadManager(processor, concurrency=concurrency, max_jobs=capacity, history=history)
    if isinstance(application.bot, HealthExtBot):
        object.__setattr__(application.bot, '_runtime_metrics', manager.metrics)
    await asyncio.to_thread(runtime_support.reap_work)
    application.bot_data["download_manager"] = manager
    application.bot_data["access_requests"] = AccessRequests(
        CONFIG_PATH.parent / "access_requests.json", ADMIN_USER_IDS,
        ALLOWED_USER_IDS, grant_requested_user,
    )
    application.bot_data['chat_applications'] = ChatApplications(
        CONFIG_PATH.parent / 'chat_applications.json', ADMIN_USER_IDS,
        ALLOWED_GROUP_IDS, ALLOWED_CHANNEL_IDS, grant_requested_chat)
    application.bot_data['review_desk'] = ReviewDesk(application.bot_data['access_requests'])
    manager.start()
    for name in ("access_requests", "chat_applications"):
        try:
            await application.bot_data[name].recover(application.bot)
        except Exception:
            logger.warning("%s initial recovery failed", name)
    application.bot_data["access_recovery_task"] = asyncio.create_task(
        recover_access_requests(application)
    )


async def shutdown_jobs(application) -> None:
    recovery_task = application.bot_data.pop("access_recovery_task", None)
    if recovery_task is not None:
        recovery_task.cancel()
        await asyncio.gather(recovery_task, return_exceptions=True)
    manager = application.bot_data.get("download_manager")
    if manager is None:
        return
    for job in list(manager.jobs.values()):
        if job.state == "queued":
            job.cancel_event.set()
            job.state = "cancelling"
    notices = []
    for job in list(manager.jobs.values()):
        if job.state == "cancelling" and job.task is None:
            notices.append(asyncio.create_task(asyncio.wait_for(
                edit_job_status(job, ui.task_notice(
                    "任务已取消", "服务正在停止，请重新发送链接。",
                    display_banner_name(job.banner_id), job.banner_id)), 2)))
    if notices:
        done, pending = await asyncio.wait(notices, timeout=2)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)
    await manager.shutdown(timeout=30)


async def cancel_download(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update) or update.effective_message is None:
        return
    manager = context.application.bot_data.get("download_manager")
    if manager is None:
        await reply_html(update.effective_message, ui.notice("暂无任务", "当前没有可取消的任务。发送 Banner 页面链接即可开始下载。"))
        return
    banner_id = None
    if context.args:
        candidate = extract_link(" ".join(context.args))
        banner_id = extract_banner_id(candidate) if candidate else None
        if not banner_id:
            await reply_html(update.effective_message, ui.notice(
                "取消下载", "发送 /cancel，或 /cancel 完整链接或原始 ID。"))
            return
    user = update.effective_user
    jobs = manager.cancel(update.effective_chat.id, user.id if user else None,
                          admin=is_admin(update), banner_id=banner_id)
    for job in jobs:
        await edit_job_status(job, cancel_card(job))
    detail = (("文件可能已发送，请先检查当前对话。" if any(job.upload_started for job in jobs)
               else "已请求取消当前对话中的匹配任务。")
              if jobs else "当前没有你可以取消的匹配任务。发送 Banner 页面链接即可开始下载。")
    await reply_html(update.effective_message, ui.notice("已请求取消" if jobs else "暂无匹配任务", detail))


# ---------------------------------------------------------------------------
# 命令与消息处理
# ---------------------------------------------------------------------------

async def bot_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_allowed(update) or update.effective_message is None:
        return
    await navigation_reply(update, context, ui.card(
        "Banner Bot", f"当前版本：<code>v{ui.text(BOT_VERSION)}</code>",
        actions=[ui.command("start", "返回")], prefer_rich=True))


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    # Public documentation never creates an application or grants download rights.
    if update.effective_message is None or update.effective_chat is None:
        return
    pending = context.application.bot_data.get("pending_admin_commands", {})
    if update.effective_user is not None:
        pending.pop((update.effective_chat.id, update.effective_user.id), None)
    message = update.effective_message
    content = ui.user_help(show_home=is_allowed(update))
    metadata = getattr(message, "api_kwargs", {}) or {}
    if (getattr(message, "is_widget", False) or metadata.get("widget")
            or getattr(message, "widget", None)):
        # Old Widget chat_data updates are limited to 1024 bytes and would
        # truncate this guide. An explicit help tap opens a full Rich reply.
        await cards.send(context.bot, update.effective_chat.id, content,
                         chat_type=update.effective_chat.type,
                         reply_to_message_id=message.message_id,
                         message_thread_id=getattr(message, "message_thread_id", None))
    else:
        await navigation_reply(update, context, content)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat = update.effective_chat
    if (user and chat and chat.type == "private"
            and user.id not in ALLOWED_USER_IDS and user.id not in ADMIN_USER_IDS):
        await context.application.bot_data["access_requests"].request(update, context)
        return
    if not is_allowed(update):
        return

    welcome = ui.welcome(is_admin=is_admin(update), private=bool(chat and chat.type == 'private'))
    await navigation_reply(update, context, welcome)

async def handle_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Extract the link and enqueue promptly; never await a whole download here."""
    if not is_allowed(update):
        return
    message = update.effective_message
    if message is None:
        return
    request = None
    # PTB 22.8 Rich-only Messages have neither text nor caption. Authenticate
    # their current source before ordinary text extraction or any await.
    if own_inline_marker(message) or inline_protocol.has_rich_source(message):
        if not isinstance(update, Update) or update.message is not message:
            return
        request = inline_protocol.claim_reply_message(
            message, context, allowed=lambda uid: uid in ALLOWED_USER_IDS or uid in ADMIN_USER_IDS,
            extract=extract_link, identify=extract_banner_id)
        if request is None:
            return
        banner_id = request.banner
        link = ui.banner_url(banner_id)
    else:
        if not (message.text or message.caption) or await handle_admin_input(update, context):
            return
        text = (message.text or message.caption or "").strip()
        inline_marker = text.startswith(DOWNLOAD_PREFIX)
        if inline_marker:
            lines = text.splitlines()
            raw_id = lines[1].strip() if len(lines) >= 2 else ""
            link = extract_message_link(message) or extract_link(raw_id)
        else:
            link = extract_message_link(message)
        banner_id = extract_banner_id(link) if link else None
    if not banner_id:
        if update.effective_chat and update.effective_chat.type == "private":
            await reply_html(message, ui.notice(
                "无法识别链接", "请打开 OpenBanners 或 Bannergress 的 Banner 页面，复制完整链接并发送给机器人。"))
        return
    await enqueue_banner(update, context, banner_id, link, request=request,
                         source='inline' if request is not None else 'link')


async def enqueue_banner(update, context, banner_id, link, *, source, request=None):
    """Give a history tap its own progress message, just like a new link."""
    if not is_allowed(update):
        return
    message = update.effective_message
    manager = context.application.bot_data.get("download_manager")
    if manager is None or manager.closing:
        await reply_html(message, ui.notice("服务暂不可用", "请稍后重新发送链接。"))
        return
    chat_id = update.effective_chat.id
    if manager.find(chat_id, banner_id) is not None:
        await reply_html(message, ui.task_notice(
            "任务已存在", "该 Banner 已在当前对话中排队或处理中，无需重复提交。",
            display_banner_name(banner_id), banner_id))
        return
    if len(manager.jobs) >= manager.max_jobs:
        await reply_html(message, ui.notice("任务队列已满", "请稍后重新发送链接。"))
        return
    title = display_banner_name(banner_id)[:250]
    try:
        status_msg = await reply_html(message, ui.queued(title, banner_id))
    except cards.ProgressRenderRejected as exc:
        await cards.progress_failure(
            message.get_bot(), message.chat.id, exc.reason, reply_to_message_id=message.message_id,
            message_thread_id=getattr(message, "message_thread_id", None))
        return
    if not is_allowed(update) or (request is not None and not inline_dependencies()["allowed"](request.owner)):
        await safe_edit(status_msg, ui.notice("权限已变更", "任务未入队。", prefer_rich=True))
        return
    user = update.effective_user
    job = DownloadJob(chat_id=chat_id, banner_id=banner_id, banner_url=link,
                      owner_id=user.id if user else None, status_message=status_msg,
                      reply_to_message_id=message.message_id,
                      message_thread_id=getattr(message, 'message_thread_id', None),
                      history_source=source, result_title=title)
    try:
        _, created = manager.submit(job)
    except QueueFull:
        await safe_edit(status_msg, ui.notice("任务队列已满", "请稍后重新发送链接。"))
        return
    if not created:
        await safe_edit(status_msg, ui.task_notice(
            "任务已存在", "该 Banner 已在当前对话中排队或处理中，无需重复提交。",
            title, banner_id))
        return



# ---------------------------------------------------------------------------
# Inline 查询
# ---------------------------------------------------------------------------

def inline_dependencies():
    return dict(allowed=lambda uid: uid in ALLOWED_USER_IDS or uid in ADMIN_USER_IDS,
                extract=extract_link, identify=extract_banner_id, label=display_banner_name)


async def inline_query(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await inline_protocol.answer(update, context, **inline_dependencies())


async def enqueue_inline(job, context):
    data = context.application.bot_data
    job.storage_chat_id = data.get('inline_storage_chat_id')
    job.history_source = 'inline'
    job.result_title = display_banner_name(job.banner_id)
    manager = data.get('download_manager')
    if manager is None or manager.closing:
        return False
    _, created = manager.submit(job)
    return created

# ---------------------------------------------------------------------------
# 管理员命令
# ---------------------------------------------------------------------------

def _persist_lists(*, allowed_user_ids=None, allowed_channel_ids=None,
                   allowed_group_ids=None, admin_user_ids=None) -> None:
    candidates = {
        "allowed_user_ids": set(ALLOWED_USER_IDS if allowed_user_ids is None else allowed_user_ids),
        "allowed_channel_ids": set(ALLOWED_CHANNEL_IDS if allowed_channel_ids is None else allowed_channel_ids),
        "allowed_group_ids": set(ALLOWED_GROUP_IDS if allowed_group_ids is None else allowed_group_ids),
        "admin_user_ids": set(ADMIN_USER_IDS if admin_user_ids is None else admin_user_ids),
    }
    for key, values in candidates.items():
        if key in {"allowed_user_ids", "admin_user_ids"}:
            valid = all(type(value) is int and value > 0 for value in values)
        else:
            valid = all(type(value) is int and value != 0 for value in values)
        if not valid:
            raise ValueError("Invalid allowlist ID")
    updated = dict(cfg)
    updated.update({key: sorted(values) for key, values in candidates.items()})
    save_config(updated)
    cfg.clear()
    cfg.update(updated)
    for target, values in ((ALLOWED_USER_IDS, candidates["allowed_user_ids"]),
                           (ALLOWED_CHANNEL_IDS, candidates["allowed_channel_ids"]),
                           (ALLOWED_GROUP_IDS, candidates["allowed_group_ids"]),
                           (ADMIN_USER_IDS, candidates["admin_user_ids"])):
        target.clear()
        target.update(values)

def _allowlist_groups():
    return [
        ("users", ALLOWED_USER_IDS, "user"),
        ("groups", ALLOWED_GROUP_IDS, "chat"),
        ("channels", ALLOWED_CHANNEL_IDS, "chat"),
        ("admins", ADMIN_USER_IDS, "user"),
    ]


def _private_admin_page(update):
    chat = update.effective_chat
    return chat is not None and chat.type == "private"


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    if not _private_admin_page(update):
        await navigation_reply(update, context, ui.notice(
            "请私聊机器人", "为保护访问名单，请在与机器人的私聊中打开权限管理。",
            actions=[ui.command("start", "返回")], prefer_rich=True))
        return
    await navigation_reply(update, context, ui.admin_help())


async def list_lists(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    if not _private_admin_page(update):
        await navigation_reply(update, context, ui.notice(
            "请私聊机器人", "为保护访问名单，请在与机器人的私聊中查看名单。",
            actions=[ui.command("start", "返回")], prefer_rich=True))
        return
    await navigation_reply(update, context, ui.allowlist_index(_allowlist_groups()))


async def show_allowlist_page(update, context, kind, page):
    if not is_admin(update) or not _private_admin_page(update):
        return
    keys = {"users": ("用户", ALLOWED_USER_IDS, "user"),
            "groups": ("群组", ALLOWED_GROUP_IDS, "chat"),
            "channels": ("频道", ALLOWED_CHANNEL_IDS, "chat"),
            "admins": ("管理员", ADMIN_USER_IDS, "user")}
    if kind not in keys:
        return
    label, ids, identity_kind = keys[kind]
    try:
        page = max(0, int(page))
    except (TypeError, ValueError):
        return
    page_size = 3
    ordered = sorted(int(value) for value in ids)
    selected = ordered[page * page_size:(page + 1) * page_size]
    if page > 0 and not selected:
        return
    directory = context.application.bot_data["identity_directory"]
    await directory.resolve_many(context.bot, [(label, selected, identity_kind)])
    entries = directory.entries(selected, "user" if identity_kind == "user" else "chat")
    card = ui.allowlist_page(label, entries, page, kind=kind, total=len(ordered), page_size=page_size)
    await navigation_reply(update, context, card)

async def _modify(update: Update, context: ContextTypes.DEFAULT_TYPE, target: set, add: bool, label: str) -> None:
    if not is_admin(update):
        return
    if not context.args:
        await reply_html(update.effective_message, ui.notice("命令用法", f"/{label} <id>"))
        return
    try:
        val = int(context.args[0])
    except ValueError:
        await reply_html(update.effective_message, ui.notice("ID 格式错误", "ID 必须是数字。"))
        return
    if (label in {"adduser", "deluser", "addadmin", "deladmin"} and val <= 0) or (
            label in {"addgroup", "delgroup", "addchannel", "delchannel"} and val == 0):
        await reply_html(update.effective_message, ui.notice("ID 格式错误", "请输入有效的 Telegram ID。"))
        return
    if label == "deladmin" and val in ADMIN_USER_IDS and len(ADMIN_USER_IDS) <= 1:
        await reply_html(update.effective_message, ui.notice("无法移除", "至少需要保留一名管理员。"))
        return
    key = {"adduser": "allowed_user_ids", "deluser": "allowed_user_ids",
           "addgroup": "allowed_group_ids", "delgroup": "allowed_group_ids",
           "addchannel": "allowed_channel_ids", "delchannel": "allowed_channel_ids",
           "addadmin": "admin_user_ids", "deladmin": "admin_user_ids"}[label]
    candidate = set(target)
    if add:
        candidate.add(val)
        action = "已添加"
    else:
        candidate.discard(val)
        action = "已移除"
    _persist_lists(**{key: candidate})
    category = {"adduser": "用户", "deluser": "用户", "addgroup": "群组",
                "delgroup": "群组", "addchannel": "频道", "delchannel": "频道",
                "deladmin": "管理员"}.get(label, label)
    await reply_html(update.effective_message, ui.card(
        "名单已更新", f"{ui.text(category)}：<code>{val}</code>\n状态：{action}"))

async def adduser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_USER_IDS, True, "adduser")

async def deluser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_USER_IDS, False, "deluser")

async def addgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_GROUP_IDS, True, "addgroup")

async def delgroup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_GROUP_IDS, False, "delgroup")

async def addchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_CHANNEL_IDS, True, "addchannel")

async def delchannel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ALLOWED_CHANNEL_IDS, False, "delchannel")

async def addadmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not is_admin(update):
        return
    if not context.args:
        await reply_html(update.effective_message, ui.notice("命令用法", "/addadmin <id>"))
        return
    try:
        val = int(context.args[0])
    except ValueError:
        await reply_html(update.effective_message, ui.notice("ID 格式错误", "ID 必须是数字。"))
        return
    if val <= 0:
        await reply_html(update.effective_message, ui.notice("ID 格式错误", "管理员 ID 必须是正数。"))
        return

    was_user = val in ALLOWED_USER_IDS
    allowed_users = set(ALLOWED_USER_IDS)
    allowed_users.discard(val)
    _persist_lists(allowed_user_ids=allowed_users,
                   admin_user_ids=ADMIN_USER_IDS | {val})

    if was_user:
        await reply_html(update.effective_message, ui.card(
            "名单已更新", f"管理员：<code>{val}</code>\n状态：已从用户名单移入"))
    else:
        await reply_html(update.effective_message, ui.card(
            "名单已更新", f"管理员：<code>{val}</code>\n状态：已添加"))

async def deladmin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _modify(update, context, ADMIN_USER_IDS, False, "deladmin")

# ---------------------------------------------------------------------------
# 启动
# ---------------------------------------------------------------------------

def link_message_filter():
    """Keep normal text handling and admit only current Rich source Messages."""
    return ((filters.TEXT | filters.CAPTION) & ~filters.COMMAND) | inline_protocol.RICH_SOURCE


def main() -> None:
    app = (Application.builder().bot(HealthExtBot(token=BOT_TOKEN))
           .post_init(initialize_jobs).post_stop(shutdown_jobs).build())

    app.add_handler(TypeHandler(Update, capture_identities), group=-2)
    app.add_handler(TypeHandler(Update, widget_update), group=-1)
    for handler in inline_protocol.make_inline_handlers(**inline_dependencies(), enqueue=enqueue_inline):
        app.add_handler(handler)
    app.add_handler(CallbackQueryHandler(card_callback, pattern=r"^card:"))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("version", bot_version))
    app.add_handler(CallbackQueryHandler(approval_callback, pattern=r"^access:"))
    app.add_handler(CallbackQueryHandler(chat_application_callback, pattern=r'^chatapp:'))
    app.add_handler(CallbackQueryHandler(review_callback, pattern=r'^review:'))
    app.add_handler(MessageHandler(filters.StatusUpdate.CHAT_SHARED, chat_shared_update))
    for name in ('stats', 'search', 'approve_all', 'reject_all', 'clear_history', 'review_note'):
        app.add_handler(CommandHandler(name, admin_review_command))
    app.add_handler(CommandHandler('applygroup', apply_group_command))
    app.add_handler(CommandHandler('applychannel', apply_channel_command))
    app.add_handler(CommandHandler('mychats', chat_application_command))
    app.add_handler(CommandHandler('history', history_command))
    app.add_handler(CommandHandler("cancel", cancel_download))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("list", list_lists))
    app.add_handler(CommandHandler("adduser", adduser))
    app.add_handler(CommandHandler("deluser", deluser))
    app.add_handler(CommandHandler("addgroup", addgroup))
    app.add_handler(CommandHandler("delgroup", delgroup))
    app.add_handler(CommandHandler("addchannel", addchannel))
    app.add_handler(CommandHandler("delchannel", delchannel))
    app.add_handler(CommandHandler("addadmin", addadmin))
    app.add_handler(CommandHandler("deladmin", deladmin))

    app.add_handler(MessageHandler(link_message_filter(), handle_link))
    app.add_handler(
        MessageHandler(filters.UpdateType.CHANNEL_POST & (filters.TEXT | filters.CAPTION), handle_link)
    )
    app.add_handler(InlineQueryHandler(inline_query))

    logger.info("Bot v%s starting...", BOT_VERSION)
    app.run_polling(allowed_updates=[*Update.ALL_TYPES, "widget_query"])

if __name__ == "__main__":
    main()
