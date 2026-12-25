"""Private admin search and snapshot-based bulk actions for personal requests."""
from collections import Counter
import asyncio
import copy
from datetime import date, datetime, timedelta, timezone
import logging
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from access_requests import _Budget
import message_cards as cards

ZONE = timezone(timedelta(hours=8))
LABELS = {'approve_all': '批准', 'reject_all': '拒绝', 'clear_history': '清理历史'}
STATES = {'pending', 'approving', 'approved', 'declined'}
log = logging.getLogger(__name__)


def day(stamp):
    return datetime.fromtimestamp(stamp, ZONE).date() if stamp is not None else None


def filters(args):
    result = {}
    for arg in args:
        key, sep, value = arg.partition(':')
        if not sep or key in result:
            raise ValueError
        if key == 'uid' and value.isdecimal() and int(value) > 0:
            result[key] = int(value)
        elif key == 'status' and value in STATES:
            result[key] = value
        elif key == 'date':
            result[key] = date.fromisoformat(value)
        else:
            raise ValueError
    return result


def matches(row, criteria):
    return all((day(row.get('created')) if key == 'date' else row[key]) == value for key, value in criteria.items())


def removable(row):
    return row['status'] in ('approved', 'declined') and row['user_notified'] and all(ref['buttons_removed'] for ref in row['admins'].values())


class ReviewDesk:
    def __init__(self, store):
        self.store = store
        self.previews = {}

    def authorized(self, update):
        chat, user = update.effective_chat, update.effective_user
        return chat and user and chat.type == 'private' and chat.id == user.id and user.id in self.store.admin_ids

    async def command(self, update, context, name):
        if not self.authorized(update):
            return
        msg, uid = update.effective_message, update.effective_user.id
        args = list(context.args or [])
        store = self.store
        rows = store._state['requests']
        if name == 'stats':
            today = datetime.now(ZONE).date()
            counts = Counter(r['status'] for r in rows.values())
            decided = counts['approved'] + counts['declined']
            durations = [max(0, r['decided'] - r['created']) for r in rows.values() if 'created' in r and 'decided' in r and r['status'] in ('approved', 'declined')]
            average = f'{sum(durations) / len(durations) / 60:.1f} 分钟' if durations else '暂无样本'
            rate = f'{counts["approved"]/decided:.1%}' if decided else '暂无样本'
            ranking = Counter(r['uid'] for r in rows.values()).most_common(10)
            top = '、'.join(f'{who}（{n}）' for who, n in ranking) or '暂无'
            runtime = context.application.bot_data['download_manager']
            await msg.reply_text(f'个人申请 {len(rows)} · 待审 {counts["pending"]} · 已结案通过率 {rate}\n今日新增 {sum(day(r.get("created")) == today for r in rows.values())} · 今日通过 {sum(r["status"] == "approved" and day(r.get("decided")) == today for r in rows.values())}（UTC+8）\n平均审批用时 {average}\n申请次数前十 {top}\n\n本次运行\n' + runtime.metrics.summary(runtime))
            return
        if name == 'review_note':
            token = args[0] if args else ''
            note = ' '.join(args[1:])
            if args and args[0] in {'pending', 'approving', 'approved', 'declined'}:
                await msg.reply_text('用法 /review_note 申请编号 备注（最多 160 字）。')
                return
            if token not in rows or not 1 <= len(note) <= 160:
                await msg.reply_text('用法 /review_note 申请编号 备注（最多 160 字）。编号可用 /search 查询。')
                return
            async with store._lock:
                store._change(token, note=note, note_actor=uid)
                row = store._state['requests'][token]
                for ref in row['admins'].values():
                    try:
                        await cards.edit(context.bot, ref['chat_id'], ref['message_id'],
                                         store._admin_text(row), is_widget=ref.get('widget', False),
                                         is_rich=ref.get('rich', False),
                                         reply_markup=store._keyboard(token) if row['status'] == 'pending' else None)
                    except Exception:
                        # Telegram transport failures are intentionally isolated from
                        # the durable note transaction; never log exception text because
                        # third-party errors may contain credentials or request URLs.
                        pass
            await msg.reply_text('审批备注已保存。')
            return
        if name in ('approve_all', 'reject_all') and args[:1] == ['pending']:
            args.pop(0)
        try:
            criteria = filters(args)
        except ValueError:
            await msg.reply_text('筛选条件可组合使用 uid:123、status:pending、date:2026-12-08。日期按 UTC+8。')
            return
        selected = []
        for token, row in reversed(rows.items()):
            try:
                if matches(row, criteria):
                    selected.append((token, row))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        if name == 'search':
            lines = [f"{r['uid']} · {r['status']} · {token}\n{day(r.get('created')) or '旧记录，日期未知'} · {r.get('note') or '无备注'}" for token, r in selected[:15]]
            await msg.reply_text(f'匹配 {len(selected)} 项，显示最近 15 项。\n' + ('\n'.join(lines) or '暂无匹配申请。'))
            return
        tokens = [t for t, r in selected if (removable(r) if name == 'clear_history' else r['status'] == 'pending')][:20]
        if not tokens:
            await msg.reply_text('暂无可处理的匹配申请。')
            return
        nonce = secrets.token_hex(8)
        preview = {'nonce': nonce, 'tokens': tokens, 'name': name, 'until': time.monotonic() + 300}
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton('确认' + LABELS[name], callback_data='review:' + nonce)]])
        ids = '\n'.join(f"{rows[t]['uid']} · {t}" for t in tokens)
        sent = await msg.reply_text(f'本次{LABELS[name]} {len(tokens)} 项（每批最多 20 项）。五分钟内确认。\n{ids}', reply_markup=keyboard)
        preview['mid'] = sent.message_id
        self.previews[uid] = preview

    async def confirm(self, update, context):
        q = update.callback_query
        if not self.authorized(update):
            await q.answer()
            return
        actor = update.effective_user.id
        preview = self.previews.get(actor)
        if (not preview or q.message is None or q.message.chat.id != actor
                or q.data != 'review:' + preview['nonce'] or q.message.message_id != preview['mid']
                or time.monotonic() >= preview['until']):
            await q.answer('预览已过期，请重新筛选。')
            return
        self.previews.pop(actor)
        await q.answer('正在处理…')
        store = self.store
        count = 0
        # Only records whose state transition committed are eligible for the
        # notification pass.  In particular, a failed approval must not cause an
        # unrelated pending record (or the failed record itself) to be retried in
        # this confirmation transaction.
        transitioned = []
        async with store._lock:
            for token in preview['tokens']:
                try:
                    row = store._state['requests'].get(token)
                    if not row:
                        continue
                    if preview['name'] == 'clear_history':
                        if not removable(row):
                            continue
                        state = copy.deepcopy(store._state)
                        del state['requests'][token]
                        if state['current'].get(str(row['uid'])) == token:
                            del state['current'][str(row['uid'])]
                        store._commit(state)
                    elif row['status'] == 'pending' and preview['name'] == 'approve_all':
                        store._change(token, status='approving', decided=time.time(), actor=actor, user_notified=False)
                        try:
                            store._finish_approval(token)
                        except Exception:
                            # Keep the durable 'approving' state; recovery retries it.
                            continue
                    elif row['status'] == 'pending':
                        store._change(token, status='declined', decided=time.time(), actor=actor, user_notified=False)
                    else:
                        continue
                    count += 1
                    if preview['name'] != 'clear_history':
                        transitioned.append(token)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Keep one malformed/persistently failing record from aborting
                    # the batch, and do not expose exception payloads in logs.
                    log.warning('Bulk admin action deferred for one request')
        try:
            await q.edit_message_text(f'已{LABELS[preview["name"]]} {count} 项。')
        except Exception:
            log.warning('Bulk admin result message could not be edited')
        if preview['name'] != 'clear_history':
            async with store._lock:
                budget = _Budget()
                for token in transitioned:
                    if token in store._state['requests'] and budget.used < budget.limit:
                        try:
                            await store._deliver(context.bot, token, budget)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.warning('Bulk admin notification deferred for one request')
