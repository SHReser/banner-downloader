"""Standalone, single-process Telegram access applications (PTB >= 22.7).

No bot configuration is imported. grant_user(uid) must synchronously and
idempotently persist the allowlist before returning. The supplied sets remain
shared with the caller. Use one AccessRequests instance per state file.

request/callback return True when handled, False for unrelated updates or
already-authorized callers. CallbackQueryHandler pattern: r'^access:'.
recover(bot) retries at most 20 records/network operations per invocation.
Telegram delivery is at-least-once across a crash between send and JSON commit;
all normally delivered administrator messages retain persistent references.
"""

import asyncio
import copy
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import tempfile
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

import message_cards as cards
from message_ui import card, command, notice, text as ui_text


_LOG = logging.getLogger(__name__)
_TOKEN = re.compile(r"[0-9a-f]{24}\Z")
_CALLBACK = re.compile(r"access:(approve|decline):([0-9a-f]{24})\Z")
_STATUSES = {"pending", "approving", "approved", "declined"}


class AccessRequestsError(RuntimeError):
    """Invalid persistent state or an unsuccessful atomic state write."""


class _Budget:
    def __init__(self, limit=20):
        self.limit = limit
        self.used = 0

    def take(self):
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


def _positive_id(value):
    return type(value) is int and value > 0


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class AccessRequests:
    def __init__(self, path, admin_ids: set, allowed_ids: set, grant_user):
        if not isinstance(admin_ids, set) or not isinstance(allowed_ids, set):
            raise TypeError("admin_ids and allowed_ids must be sets")
        if any(not _positive_id(uid) for uid in admin_ids | allowed_ids):
            raise ValueError("user IDs must be positive integers")
        if not callable(grant_user):
            raise TypeError("grant_user must be callable")
        self.path = Path(path)
        self.admin_ids = admin_ids
        self.allowed_ids = allowed_ids
        self.grant_user = grant_user
        self._lock = asyncio.Lock()
        try:
            with self.path.open(encoding="utf-8") as source:
                state = json.load(source, object_pairs_hook=_unique_object)
        except FileNotFoundError:
            state = {"version": 1, "current": {}, "requests": {}}
        except (OSError, ValueError) as exc:
            raise AccessRequestsError("Cannot read access request state") from exc
        self._validate(state)
        self._state = state
        self._recover_offset = 0

    @staticmethod
    def _validate(state):
        try:
            if (not isinstance(state, dict) or type(state.get("version")) is not int
                    or state["version"] != 1 or not isinstance(state["current"], dict)
                    or not isinstance(state["requests"], dict)):
                raise ValueError()
            for token, row in state["requests"].items():
                if (not _TOKEN.fullmatch(token) or not isinstance(row, dict)
                        or not _positive_id(row["uid"]) or row["status"] not in _STATUSES
                        or not (row["username"] is None or isinstance(row["username"], str))
                        or type(row["user_notified"]) is not bool
                        or not isinstance(row["admins"], dict)
                        or ('created' in row and (type(row['created']) not in (int, float) or not math.isfinite(row['created']) or row['created'] < 0))
                        or ('previous_count' in row and (type(row['previous_count']) is not int or row['previous_count'] < 0))
                        or ('decided' in row and row['decided'] is not None and (type(row['decided']) not in (int, float) or not math.isfinite(row['decided']) or row['decided'] < 0))
                        or ('note' in row and (not isinstance(row['note'], str) or len(row['note']) > 160))):
                    raise ValueError()
                for admin, ref in row["admins"].items():
                    if (not admin.isdecimal() or str(int(admin)) != admin or int(admin) <= 0
                            or not isinstance(ref, dict) or ref["chat_id"] != int(admin)
                            or not _positive_id(ref["message_id"])
                            or type(ref["buttons_removed"]) is not bool
                            or ("widget" in ref and type(ref["widget"]) is not bool)
                            or ("rich" in ref and type(ref["rich"]) is not bool)):
                        raise ValueError()
            for uid, token in state["current"].items():
                if (not uid.isdecimal() or str(int(uid)) != uid or int(uid) <= 0
                        or token not in state["requests"]
                        or state["requests"][token]["uid"] != int(uid)):
                    raise ValueError()
            for token, row in state["requests"].items():
                if row["status"] in {"pending", "approving"} and state["current"].get(str(row["uid"])) != token:
                    raise ValueError()
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise AccessRequestsError("Invalid access request state") from exc

    def _commit(self, state):
        """Publish memory only after os.replace succeeds; never truncate JSON."""
        name = None
        try:
            fd, name = tempfile.mkstemp(prefix="." + self.path.name + ".", dir=self.path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                os.fchmod(output.fileno(), 0o600)
                json.dump(state, output, ensure_ascii=False, separators=(",", ":"))
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.path)
        except (OSError, ValueError, TypeError) as exc:
            raise AccessRequestsError("Cannot persist access request state") from exc
        finally:
            if name is not None and os.path.exists(name):
                os.unlink(name)
        self._state = state

    def _change(self, token, **changes):
        state = copy.deepcopy(self._state)
        state["requests"][token].update(changes)
        self._commit(state)

    @staticmethod
    def _keyboard(token):
        return InlineKeyboardMarkup([[
            InlineKeyboardButton("拒绝", callback_data="access:decline:" + token, style="primary"),
            InlineKeyboardButton("批准", callback_data="access:approve:" + token, style="primary"),
        ]])

    @staticmethod
    def _admin_text(row):
        uid = row["uid"]
        title, status = {
            "pending": ("收到访问申请", "等待审核"),
            "approving": ("访问申请处理中", "正在批准"),
            "approved": ("访问申请已批准", "已批准"),
            "declined": ("访问申请已拒绝", "已拒绝"),
        }[row["status"]]
        lines = [f"状态：<b>{status}</b>", f"用户 ID：<code>{uid}</code>"]
        if row.get('previous_count'):
            lines.append(f"历史申请：{int(row['previous_count'])} 次")
        if row.get('note'):
            lines.append('审批备注：' + ui_text(row['note'], limit=160))
        if row["username"]:
            lines.append("用户名：@" + ui_text(row["username"], limit=64))
        body = "<blockquote>" + "\n".join(lines) + "</blockquote>"
        hint = "请选择下方操作完成审核。" if row["status"] == "pending" else "此申请的审批操作已结束。"
        return card(title, body, hint=hint,
                    actions=[{"text": "查看申请用户", "url": f"tg://user?id={uid}"}])

    def _user_text(self, row):
        apply = [command('help'), command('applygroup', row='chats'), command('applychannel', row='chats'), command('mychats')]
        if row["status"] == "approved":
            return notice("访问申请已批准", "你已获得机器人使用权限。",
                          hint="把 Banner 页面链接复制并发送给机器人即可开始下载。使用说明请点按“使用帮助”。", actions=apply)
        if row["status"] == "declined":
            return notice("访问申请未获批准", "管理员已拒绝本次访问申请。",
                          hint="如需重新申请，请点按“重新申请”。",
                          actions=[*apply, command("start", "重新申请")])
        if any(str(uid) in row["admins"] for uid in self.admin_ids):
            return notice("访问申请已提交", "已通知管理员，请等待审核。",
                          hint="审核结果会在当前对话通知你。", actions=apply)
        return notice("访问申请已保存", "管理员通知尚未送达。",
                      hint="请稍后点按“重试通知”。",
                      actions=[*apply, command("start", "重试通知")])

    async def _send(self, bot, *, chat_id, text, reply_markup=None):
        try:
            return await cards.send(bot, chat_id, text, chat_type="private",
                                    reply_markup=reply_markup)
        except Exception:
            # Do not include Telegram exception payloads: transports can echo
            # request URLs or authorization material.
            _LOG.warning("Access request message delivery failed")
            return None

    async def _answer(self, query, text):
        try:
            await query.answer(text=text, show_alert=True)
        except Exception:
            _LOG.warning("Access request callback answer failed")

    def _finish_approval(self, token):
        row = self._state["requests"][token]
        uid = row["uid"]
        if uid not in self.allowed_ids:
            before = set(self.allowed_ids)
            try:
                result = self.grant_user(uid)
                if hasattr(result, "__await__"):
                    if hasattr(result, "close"):
                        result.close()
                    raise TypeError("grant_user must be synchronous")
            except BaseException:
                # A failing writer must not accidentally grant in memory.
                self.allowed_ids.clear()
                self.allowed_ids.update(before)
                raise
            self.allowed_ids.add(uid)
        # If this commit fails, 'approving' is durable. Recovery recognizes an
        # already granted uid and completes without invoking grant_user again.
        self._change(token, status="approved", user_notified=False)

    async def _deliver(self, bot, token, budget):
        row = self._state["requests"][token]
        if row["status"] == "approving":
            self._finish_approval(token)
            row = self._state["requests"][token]
        if row["status"] == "pending":
            for admin in sorted(self.admin_ids):
                if str(admin) in self._state["requests"][token]["admins"]:
                    continue
                if not budget.take():
                    return
                message = await self._send(bot, chat_id=admin, text=self._admin_text(row),
                                           reply_markup=self._keyboard(token))
                if message is None:
                    continue
                state = copy.deepcopy(self._state)
                state["requests"][token]["admins"][str(admin)] = {
                    "chat_id": admin, "message_id": message.message_id,
                    "buttons_removed": False, "widget": bool(message.is_widget),
                    "rich": bool(getattr(message, "is_rich", False))}
                try:
                    self._commit(state)
                except AccessRequestsError:
                    # Avoid leaving active, unrecorded buttons when local disk fails.
                    try:
                        await cards.edit(bot, admin, message.message_id, self._admin_text(row),
                                         is_widget=message.is_widget, is_rich=bool(getattr(message, "is_rich", False)),
                                          reply_markup=None)
                    except Exception:
                        _LOG.warning("Cannot remove unrecorded access buttons")
                    raise
        else:
            for admin, ref in list(row["admins"].items()):
                if ref["buttons_removed"]:
                    continue
                if not budget.take():
                    return
                try:
                    await cards.edit(bot, ref["chat_id"], ref["message_id"], self._admin_text(row),
                                     is_widget=ref.get("widget", False), is_rich=ref.get("rich", False), reply_markup=None)
                except BadRequest as exc:
                    if not any(s in str(exc).lower() for s in
                               ("message is not modified", "message to edit not found")):
                        _LOG.warning("Cannot update completed access message")
                        continue
                except Exception:
                    _LOG.warning("Cannot update completed access message")
                    continue
                state = copy.deepcopy(self._state)
                state["requests"][token]["admins"][admin]["buttons_removed"] = True
                self._commit(state)
        row = self._state["requests"][token]
        if not row["user_notified"] and budget.take():
            message = await self._send(bot, chat_id=row["uid"], text=self._user_text(row))
            if message is not None:
                self._change(token, user_notified=True)

    async def request(self, update, context):
        user, chat = update.effective_user, update.effective_chat
        if (user is None or chat is None or chat.type != "private"
                or chat.id != user.id or getattr(user, "is_bot", False)):
            return False
        uid = user.id
        async with self._lock:
            token = self._state["current"].get(str(uid))
            row = self._state["requests"].get(token)
            if uid in self.admin_ids or uid in self.allowed_ids:
                if row and (row["status"] == "approving" or not row["user_notified"]):
                    try:
                        await self._deliver(context.bot, token, _Budget())
                    except Exception:
                        _LOG.warning("Cannot recover authorized user's application")
                    return True
                return False
            try:
                if row is None or row['status'] == 'approved' or (row['status'] == 'declined' and row['user_notified']):
                    token = secrets.token_hex(12)
                    state = copy.deepcopy(self._state)
                    state["current"][str(uid)] = token
                    state["requests"][token] = {
                        "uid": uid, "username": user.username, "status": "pending",
                        "created": time.time(), "previous_count": sum(r['uid'] == uid for r in state['requests'].values()),
                        "user_notified": False, "admins": {}}
                    self._commit(state)
                elif row["status"] == "pending":
                    self._change(token, user_notified=False)
                await self._deliver(context.bot, token, _Budget())
            except Exception:
                _LOG.warning("Cannot process access application")
                await self._send(context.bot, chat_id=uid,
                                 text=notice("申请处理未完成", "暂时无法完成申请处理。",
                                             hint="请稍后发送 /start 重试。"))
            return True

    async def callback(self, update, context):
        query = update.callback_query
        if query is None or not isinstance(query.data, str) or not query.data.startswith("access:"):
            return False
        async with self._lock:
            actor = query.from_user.id
            if actor not in self.admin_ids:
                await self._answer(query, "你没有审批权限。")
                return True
            match = _CALLBACK.fullmatch(query.data)
            row = self._state["requests"].get(match[2]) if match else None
            if row is None or self._state["current"].get(str(row["uid"])) != match[2]:
                await self._answer(query, "这条申请已失效。")
                return True
            token, action = match[2], match[1]
            ref = row["admins"].get(str(actor))
            message = query.message
            if (ref is None or message is None or message.chat.id != ref["chat_id"]
                    or message.message_id != ref["message_id"]):
                await self._answer(query, "这条审批消息无效。")
                return True
            if row["status"] != "pending":
                await self._answer(query, "这条申请已处理或正在处理。")
                return True
            try:
                if action == "approve":
                    self._change(token, status="approving", actor=actor, decided=time.time())
                    self._finish_approval(token)
                else:
                    self._change(token, status="declined", user_notified=False, actor=actor, decided=time.time())
                await self._deliver(context.bot, token, _Budget())
            except Exception:
                _LOG.warning("Access approval or persistence failed")
                status = self._state["requests"][token]["status"]
                if status == "approved":
                    text = "已批准，部分通知或消息更新待重试。"
                elif status == "declined":
                    text = "已拒绝，部分通知或消息更新待重试。"
                else:
                    text = "审批尚未完成，请稍后重试。"
                await self._answer(query, text)
                return True
            row = self._state["requests"][token]
            text = "已批准。" if action == "approve" else "已拒绝。"
            if not row["user_notified"]:
                text += "用户通知尚未送达，将稍后重试。"
            await self._answer(query, text)
            return True

    async def recover(self, bot):
        """Retry bounded work; return attempted Telegram operation count.

        Call at initialize and optionally periodically. Repeated calls are safe.
        Failures stay pending and are logged. No task is scheduled implicitly.
        """
        async with self._lock:
            budget = _Budget()
            tokens = list(self._state["requests"])
            if not tokens:
                return 0
            offset = self._recover_offset % len(tokens)
            tokens = tokens[offset:] + tokens[:offset]
            scanned = 0
            for token in tokens[:20]:
                if budget.used >= budget.limit:
                    break
                scanned += 1
                try:
                    await self._deliver(bot, token, budget)
                except Exception:
                    _LOG.warning("Access request recovery failed")
            self._recover_offset = (offset + scanned) % len(tokens)
            return budget.used
