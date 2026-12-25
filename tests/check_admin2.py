import asyncio
import unittest
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import admin_requests


def upd(uid=9, *, chat_id=None, chat_type="private", message=None, query=None):
    chat_id = uid if chat_id is None else chat_id
    return SimpleNamespace(
        effective_user=SimpleNamespace(id=uid),
        effective_chat=SimpleNamespace(id=chat_id, type=chat_type),
        effective_message=message or SimpleNamespace(reply_text=AsyncMock()),
        callback_query=query,
    )


class Store:
    def __init__(self, rows=None):
        self.admin_ids = {9}
        self._state = {"requests": rows or {}, "current": {}}
        self._lock = asyncio.Lock()
        self.changed = []
        self.grants = []

    def _change(self, token, **changes):
        self._state["requests"][token].update(changes)
        self.changed.append((token, changes))

    def _finish_approval(self, token):
        self.grants.append(token)
        self._change(token, status="approved")

    def _admin_text(self, row):
        return row["status"]

    def _keyboard(self, token):
        return token

    def _commit(self, state):
        self._state = state


def row(uid=12, status="pending", *, notified=False, removed=False, created=0):
    return {"uid": uid, "status": status, "created": created,
            "user_notified": notified,
            "admins": {"9": {"chat_id": 9, "message_id": 3,
                              "buttons_removed": removed}}}


class AdminRequestsBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def test_filters_table(self):
        cases = [
            ((["uid:12", "status:pending"],), {"uid": 12, "status": "pending"}),
            ((["date:2026-12-23"],), {"date": datetime(2026, 12, 23).date()}),
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(admin_requests.filters(*args), expected)
        for args in ((["uid:0"],), (["uid:1", "uid:2"],), (["bad"],), (["status:x"],), (["date:nope"],)):
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    admin_requests.filters(*args)

    def test_matches_and_removable_table(self):
        base = row(status="approved", notified=True, removed=True, created=0)
        for criteria, expected in [({}, True), ({"uid": 12}, True), ({"status": "declined"}, False),
                                   ({"date": datetime.fromtimestamp(0, admin_requests.ZONE).date()}, True)]:
            with self.subTest(criteria=criteria):
                self.assertEqual(admin_requests.matches(base, criteria), expected)
        for status, notified, removed, expected in [("approved", True, True, True),
                                                     ("declined", True, True, True),
                                                     ("pending", True, True, False),
                                                     ("approved", False, True, False),
                                                     ("approved", True, False, False)]:
            with self.subTest(status=status, notified=notified, removed=removed):
                self.assertEqual(admin_requests.removable(row(status=status, notified=notified, removed=removed)), expected)

    async def test_authorized_requires_private_matching_admin(self):
        desk = admin_requests.ReviewDesk(Store())
        for update, expected in [(upd(), True), (upd(chat_id=10), False),
                                 (upd(chat_type="group"), False), (upd(uid=10), False),
                                 (SimpleNamespace(effective_chat=None, effective_user=None), None)]:
            with self.subTest(update=update):
                self.assertEqual(desk.authorized(update), expected)

    async def test_command_rejects_unauthorized_and_bad_filter(self):
        desk = admin_requests.ReviewDesk(Store())
        msg = SimpleNamespace(reply_text=AsyncMock())
        await desk.command(upd(uid=10, message=msg), SimpleNamespace(args=[]), "search")
        msg.reply_text.assert_not_awaited()
        msg.reply_text.reset_mock()
        await desk.command(upd(message=msg), SimpleNamespace(args=["uid:0"]), "search")
        msg.reply_text.assert_awaited_once()

    async def test_search_and_preview_only_select_pending(self):
        rows = {"a": row(1, "pending"), "b": row(2, "approved", notified=True, removed=True),
                "c": row(3, "declined", notified=True, removed=True)}
        desk = admin_requests.ReviewDesk(Store(rows))
        msg = SimpleNamespace(reply_text=AsyncMock(return_value=SimpleNamespace(message_id=44)))
        await desk.command(upd(message=msg), SimpleNamespace(args=["status:pending"]), "search")
        self.assertIn("匹配 1 项", msg.reply_text.await_args.args[0])
        msg.reply_text.reset_mock()
        await desk.command(upd(message=msg), SimpleNamespace(args=["status:pending"]), "approve_all")
        self.assertEqual(desk.previews[9]["tokens"], ["a"])

    async def test_stats_empty_and_review_note_validation(self):
        store = Store()
        desk = admin_requests.ReviewDesk(store)
        runtime = SimpleNamespace(metrics=SimpleNamespace(summary=Mock(return_value="ok")))
        msg = SimpleNamespace(reply_text=AsyncMock())
        ctx = SimpleNamespace(args=[], application=SimpleNamespace(bot_data={"download_manager": runtime}))
        await desk.command(upd(message=msg), ctx, "stats")
        self.assertIn("暂无样本", msg.reply_text.await_args.args[0])
        msg.reply_text.reset_mock()
        await desk.command(upd(message=msg), SimpleNamespace(args=["pending", "x"]), "review_note")
        msg.reply_text.assert_awaited_once()

    async def test_confirm_rejects_wrong_message_and_expired_preview(self):
        desk = admin_requests.ReviewDesk(Store({"a": row()}))
        desk.previews[9] = {"nonce": "n", "mid": 5, "until": 0, "tokens": ["a"], "name": "reject_all"}
        q = SimpleNamespace(data="review:n", message=SimpleNamespace(chat=SimpleNamespace(id=9), message_id=5), answer=AsyncMock())
        await desk.confirm(upd(message=None, query=q), SimpleNamespace())
        q.answer.assert_awaited_once()
        self.assertIn(9, desk.previews)

    async def test_confirm_reject_bulk_persists_and_delivers(self):
        store = Store({"a": row(1), "b": row(2)})
        desk = admin_requests.ReviewDesk(store)
        desk.previews[9] = {"nonce": "n", "mid": 5, "until": 9999999999,
                            "tokens": ["a", "missing", "b"], "name": "reject_all"}
        q = SimpleNamespace(data="review:n", message=SimpleNamespace(chat=SimpleNamespace(id=9), message_id=5),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
        store._deliver = AsyncMock()
        await desk.confirm(upd(query=q), SimpleNamespace(bot=object()))
        self.assertEqual([store._state["requests"][x]["status"] for x in ("a", "b")], ["declined", "declined"])
        self.assertEqual(store._deliver.await_count, 2)

    async def test_confirm_does_not_notify_failed_or_unrelated_item(self):
        store = Store({"bad": row(1), "good": row(2)})
        desk = admin_requests.ReviewDesk(store)
        desk.previews[9] = {"nonce": "n", "mid": 5, "until": 9999999999,
                            "tokens": ["bad", "good"], "name": "reject_all"}
        q = SimpleNamespace(data="review:n", message=SimpleNamespace(chat=SimpleNamespace(id=9), message_id=5),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
        original = store._change
        def change(token, **changes):
            if token == "bad":
                raise OSError("persistence failed")
            return original(token, **changes)
        store._change = Mock(side_effect=change)
        store._deliver = AsyncMock()
        bot = object()
        await desk.confirm(upd(query=q), SimpleNamespace(bot=bot))
        self.assertEqual(store._state["requests"]["bad"]["status"], "pending")
        self.assertEqual(store._state["requests"]["good"]["status"], "declined")
        store._deliver.assert_awaited_once_with(bot, "good", unittest.mock.ANY)

    async def test_confirm_approval_failure_is_not_retried_in_same_batch(self):
        store = Store({"bad": row(1), "good": row(2)})
        desk = admin_requests.ReviewDesk(store)
        desk.previews[9] = {"nonce": "n", "mid": 5, "until": 9999999999,
                            "tokens": ["bad", "good"], "name": "approve_all"}
        q = SimpleNamespace(data="review:n", message=SimpleNamespace(chat=SimpleNamespace(id=9), message_id=5),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
        original = store._finish_approval
        def finish(token):
            if token == "bad":
                raise OSError("grant failed")
            return original(token)
        store._finish_approval = Mock(side_effect=finish)
        store._deliver = AsyncMock()
        bot = object()
        await desk.confirm(upd(query=q), SimpleNamespace(bot=bot))
        self.assertEqual(store._state["requests"]["bad"]["status"], "approving")
        self.assertEqual(store._state["requests"]["good"]["status"], "approved")
        store._deliver.assert_awaited_once_with(bot, "good", unittest.mock.ANY)

    async def test_confirm_clear_history_removes_only_removable(self):
        store = Store({"ok": row(1, "approved", notified=True, removed=True),
                       "keep": row(2, "approved", notified=False, removed=True)})
        store._state["current"] = {"1": "ok", "2": "keep"}
        desk = admin_requests.ReviewDesk(store)
        desk.previews[9] = {"nonce": "n", "mid": 5, "until": 9999999999,
                            "tokens": ["ok", "keep"], "name": "clear_history"}
        q = SimpleNamespace(data="review:n", message=SimpleNamespace(chat=SimpleNamespace(id=9), message_id=5),
                            answer=AsyncMock(), edit_message_text=AsyncMock())
        await desk.confirm(upd(query=q), SimpleNamespace())
        self.assertNotIn("ok", store._state["requests"])
        self.assertNotIn("1", store._state["current"])
        self.assertIn("keep", store._state["requests"])


if __name__ == "__main__":
    unittest.main()
