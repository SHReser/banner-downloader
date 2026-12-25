"""Private Telegram chat picker and durable group/channel approval workflow."""
import asyncio
from collections import OrderedDict
import copy
import json
import logging
import math
import re
import secrets
import time
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, KeyboardButtonRequestChat, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import BadRequest, TelegramError
from access_requests import AccessRequests, _unique_object

log = logging.getLogger(__name__)
LABEL = {'group': '群组', 'channel': '频道'}
STATUS = {'pending': '待审核', 'approving': '批准中', 'approved': '已批准', 'declined': '已拒绝'}


def private_user(update):
    chat, user = update.effective_chat, update.effective_user
    if chat and user and chat.type == 'private' and chat.id == user.id and not user.is_bot:
        return user.id
    return None


def button(label, data):
    return InlineKeyboardButton(label, callback_data='chatapp:' + data)


class VerificationError(ValueError):
    pass


class ChatApplications:
    _commit = AccessRequests._commit

    def __init__(self, path, admins, groups, channels, grant):
        self.path = Path(path)
        self.admins = admins
        self.allowed = {'group': groups, 'channel': channels}
        self.grant = grant
        self.lock = asyncio.Lock()
        self.sessions = OrderedDict()
        self.offset = 0
        try:
            self._state = json.loads(self.path.read_text(), object_pairs_hook=_unique_object)
        except FileNotFoundError:
            self._state = {'version': 1, 'rows': {}}
        if (not isinstance(self._state, dict) or type(self._state.get('version')) is not int
                or self._state['version'] != 1 or not isinstance(self._state.get('rows'), dict)):
            raise ValueError('Invalid chat application state')
        for token, row in self._state['rows'].items():
            if (not isinstance(token, str) or not re.fullmatch(r'[0-9a-f]{20}', token) or not isinstance(row, dict)
                    or row.get('kind') not in LABEL or type(row.get('cid')) is not int
                    or row['cid'] >= 0 or not isinstance(row.get('title'), str)
                    or row.get('status') not in ('pending', 'approving', 'approved', 'declined')
                    or not isinstance(row.get('users'), list) or not row['users']
                    or any(type(uid) is not int or uid <= 0 for uid in row['users'])
                    or not isinstance(row.get('refs'), dict)
                    or any(not isinstance(admin, str) or not admin.isdecimal() or int(admin) <= 0
                           or type(message_id) is not int or message_id <= 0
                           for admin, message_id in row['refs'].items())
                    or not isinstance(row.get('notified'), list)
                    or any(type(uid) is not int or uid <= 0 for uid in row['notified'])
                    or not isinstance(row.get('cleared'), list)
                    or any(not isinstance(admin, str) or not admin.isdecimal() or int(admin) <= 0 for admin in row['cleared'])
                    or len(set(row['cleared'])) != len(row['cleared'])
                    or ('created' in row and (type(row['created']) not in (int, float) or not math.isfinite(row['created']) or row['created'] < 0))
                    or ('decided' in row and (type(row['decided']) not in (int, float) or not math.isfinite(row['decided']) or row['decided'] < 0))):
                raise ValueError('Invalid chat application row')

    def save(self, token, **changes):
        state = copy.deepcopy(self._state)
        state['rows'].setdefault(token, {}).update(changes)
        self._commit(state)
        return self._state['rows'][token]

    async def verify(self, bot, kind, cid, uid):
        chat = await bot.get_chat(cid)
        if chat.id != cid or chat.type not in ({'channel'} if kind == 'channel' else {'group', 'supergroup'}):
            raise VerificationError('所选对象类型不符，请重新选择。')
        member = await bot.get_chat_member(cid, bot.id)
        if (member.status != 'administrator'
                or (kind == 'channel' and not member.can_post_messages)
                or (kind == 'group' and not member.can_manage_chat)):
            raise VerificationError('请将机器人设为管理员，并允许它在群内管理聊天，或在频道发布消息。')
        applicant = await bot.get_chat_member(cid, uid)
        if applicant.status not in ('creator', 'administrator'):
            raise VerificationError('只有目标群组或频道的现任管理员可以申请。')
        return chat.title or str(cid)

    async def picker(self, update, context, kind):
        uid = private_user(update)
        if not uid:
            return
        now = time.monotonic()
        while self.sessions and (len(self.sessions) >= 4096 or next(iter(self.sessions.values()))['expires'] <= now):
            self.sessions.popitem(last=False)
        rid = secrets.randbelow(2**31 - 1) + 1
        self.sessions.pop(uid, None)
        self.sessions[uid] = dict(kind=kind, rid=rid, expires=now + 300)
        request = KeyboardButtonRequestChat(rid, chat_is_channel=kind == 'channel', bot_is_member=True,
                                            request_title=True, request_username=True)
        keyboard = ReplyKeyboardMarkup([[KeyboardButton('选择' + LABEL[kind], request_chat=request)]], resize_keyboard=True, one_time_keyboard=True)
        await context.bot.send_message(uid, '先将机器人设为目标' + LABEL[kind] + '的管理员，再于五分钟内点按选择。', reply_markup=keyboard)

    async def shared(self, update, context):
        uid = private_user(update)
        if not uid:
            return
        shared = update.effective_message.chat_shared
        session = self.sessions.get(uid)
        if not session or session['expires'] <= time.monotonic() or shared.request_id != session['rid'] or 'cid' in session:
            self.sessions.pop(uid, None)
            await context.bot.send_message(uid, '选择已失效，请重新打开申请入口。')
            return
        await context.bot.send_message(uid, '正在核实你的管理员身份和机器人权限…', reply_markup=ReplyKeyboardRemove())
        try:
            title = await self.verify(context.bot, session['kind'], shared.chat_id, uid)
        except (VerificationError, TelegramError) as exc:
            await context.bot.send_message(uid, str(exc) if isinstance(exc, VerificationError) else '暂时无法核实权限，请确认机器人仍为管理员后重新申请。')
            return
        session.update(cid=shared.chat_id, title=title)
        confirmation = await context.bot.send_message(uid, f'已核实「{title}」的权限。提交后由平台管理员审核。', reply_markup=InlineKeyboardMarkup([[button('确认提交', f'submit:{shared.request_id}')]]))
        session['confirmation_message_id'] = confirmation.message_id

    async def submit(self, uid, rid, bot, message_id):
        s = self.sessions.get(uid)
        if not s:
            return '这次选择已过期，请重新选择。'
        if s.get('expires', 0) <= time.monotonic():
            self.sessions.pop(uid, None)
            return '这次选择已过期，请重新选择。'
        # A stale callback must not destroy the user's still-valid session.
        if str(s.get('rid')) != rid or s.get('confirmation_message_id') != message_id:
            return '这次确认已失效（会话未过期），请点按最新的确认按钮。'
        if 'cid' not in s:
            self.sessions.pop(uid, None)
            return '这次选择已过期，请重新选择。'
        kind, cid = s['kind'], s['cid']
        if cid in self.allowed[kind]:
            return '这个' + LABEL[kind] + '已开通。'
        title = await self.verify(bot, kind, cid, uid)
        now = time.time()
        for token, row in reversed(self._state['rows'].items()):
            if (row['kind'], row['cid']) != (kind, cid):
                continue
            if row['status'] in ('pending', 'approving'):
                if uid not in row['users']:
                    self.save(token, users=row['users'] + [uid])
                break
            if row['status'] == 'declined' and now - row['decided'] < 3600:
                return '这条申请刚被拒绝，请在审核结束一小时后重新申请。'
            token = None
            break
        else:
            token = None
        if token is None:
            token = secrets.token_hex(10)
            self.save(token, kind=kind, cid=cid, title=title, users=[uid], created=now, status='pending', refs={}, notified=[], cleared=[])
        self.sessions.pop(uid, None)
        await self.deliver(bot, token)
        return '申请已保存，可在“我的申请”查看进度。'

    async def approve(self, bot, token):
        row = self._state['rows'][token]
        if row['cid'] not in self.allowed[row['kind']]:
            try:
                await self.verify_any(bot, row)
            except VerificationError:
                self.save(token, status='pending')
                raise
            self.grant(row['kind'], row['cid'])
        self.save(token, status='approved')

    async def deliver(self, bot, token, limit=20):
        row = self._state['rows'][token]
        if row['status'] == 'approving':
            await self.approve(bot, token)
            row = self._state['rows'][token]
        if row['status'] == 'pending':
            for admin in sorted(self.admins):
                if str(admin) in row['refs'] or limit <= 0:
                    continue
                limit -= 1
                markup = InlineKeyboardMarkup([[button('批准', 'approve:' + token), button('拒绝', 'decline:' + token)]])
                try:
                    msg = await bot.send_message(admin, f"{LABEL[row['kind']]}使用申请 · {row['title']}\n聊天 ID {row['cid']}\n申请人 {row['users'][0]} · 提交时已核实管理员权限", reply_markup=markup)
                except TelegramError:
                    log.warning('Chat review notification deferred')
                    continue
                row = self.save(token, refs={**row['refs'], str(admin): msg.message_id})
            return
        for admin, mid in row['refs'].items():
            if admin in row['cleared'] or limit <= 0:
                continue
            limit -= 1
            try:
                await bot.edit_message_text(f"{row['title']} · {STATUS[row['status']]}", chat_id=int(admin), message_id=mid)
            except BadRequest as exc:
                if not any(x in str(exc).lower() for x in ('message is not modified', 'message to edit not found')):
                    continue
            except TelegramError:
                continue
            row = self.save(token, cleared=row['cleared'] + [admin])
        for uid in row['users']:
            if uid in row['notified'] or limit <= 0:
                continue
            limit -= 1
            try:
                await bot.send_message(uid, f"{LABEL[row['kind']]}「{row['title']}」的使用申请{STATUS[row['status']]}。")
            except TelegramError:
                continue
            row = self.save(token, notified=row['notified'] + [uid])

    async def callback(self, update, context):
        uid, q = private_user(update), getattr(update, 'callback_query', None)
        if q is None or not isinstance(getattr(q, 'data', None), str):
            return
        if not uid:
            await q.answer()
            return
        parts = q.data.split(':', 2)
        if len(parts) != 3:
            await q.answer('操作已失效。')
            return
        _, action, key = parts
        if action == 'page':
            await q.answer()
            try:
                await self.mine(update, context, int(key))
            except ValueError:
                pass
            return
        await q.answer()
        async with self.lock:
            try:
                if action == 'submit':
                    if q.message is None or getattr(q.message.chat, 'id', None) != uid:
                        return
                    result = await self.submit(uid, key, context.bot, q.message.message_id)
                else:
                    row = self._state['rows'].get(key)
                    if (action not in ('approve', 'decline') or uid not in self.admins
                            or not row or row['status'] != 'pending' or q.message is None
                            or q.message.chat.id != uid or row['refs'].get(str(uid)) != q.message.message_id):
                        return
                    self.save(key, status='approving' if action == 'approve' else 'declined', actor=uid, decided=time.time())
                    await self.deliver(context.bot, key)
                    return
            except VerificationError as exc:
                result = str(exc)
            except TelegramError:
                result = '暂时无法完成核验或通知，请稍后查看申请状态。'
            except Exception:
                log.warning('Chat application callback deferred')
                result = '暂时无法完成操作，请稍后查看申请状态。'
            await context.bot.send_message(uid, result)

    async def verify_any(self, bot, row):
        for uid in row['users']:
            try:
                return await self.verify(bot, row['kind'], row['cid'], uid)
            except VerificationError:
                continue
        raise VerificationError('当前权限不满足要求，请检查管理员身份。')

    async def mine(self, update, context, page=0):
        uid = private_user(update)
        if not uid:
            return
        rows = [r for r in reversed(self._state['rows'].values()) if uid in r['users']]
        page = max(0, min(page, (len(rows) - 1) // 8))
        lines = [f"{LABEL[r['kind']]} · {r['title']} · {STATUS[r['status']]}" + ('（已移除权限）' if r['status'] == 'approved' and r['cid'] not in self.allowed[r['kind']] else '') for r in rows[page*8:page*8+8]]
        keys = []
        if page > 0:
            keys.append([button('上一页', f'page:{page-1}')])
        if len(rows) > (page + 1) * 8:
            keys.append([button('下一页', f'page:{page+1}')])
        await context.bot.send_message(uid, '\n'.join(lines) or '暂无群组或频道申请。使用 /applygroup 或 /applychannel 选择目标。', reply_markup=InlineKeyboardMarkup(keys) if keys else None)

    async def recover(self, bot):
        async with self.lock:
            tokens = list(self._state['rows'])
            if not tokens:
                return
            offset = self.offset % len(tokens)
            batch = (tokens[offset:] + tokens[:offset])[:5]
            for token in batch:
                try:
                    await self.deliver(bot, token, limit=4)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.warning('Chat application recovery deferred')
            self.offset = (offset + len(batch)) % len(tokens)
