import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import access_requests as ar


class AccessBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.json"
        self.allowed = set()
        self.grant = Mock()
        self.store = ar.AccessRequests(self.path, {91}, self.allowed, self.grant)
        self.bot = SimpleNamespace()

    def test_constructor_rejects_wrong_containers_ids_and_writer(self):
        cases = [
            ({91: True}, set(), Mock(), TypeError),
            ({True}, set(), Mock(), ValueError),
            ({0}, set(), Mock(), ValueError),
            ({91}, {-3}, Mock(), ValueError),
            ({91}, set(), None, TypeError),
        ]
        for admins, allowed, writer, error in cases:
            with self.subTest(admins=admins, allowed=allowed, writer=writer):
                with self.assertRaises(error):
                    ar.AccessRequests(self.path, admins, allowed, writer)

    def test_missing_and_corrupt_or_duplicate_json_state(self):
        self.assertEqual(self.store._state, {"version": 1, "current": {}, "requests": {}})
        for raw in ('{', '{"version":1,"version":1,"current":{},"requests":{}}',
                    '{"version":true,"current":{},"requests":{}}'):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                with self.assertRaises(ar.AccessRequestsError):
                    ar.AccessRequests(self.path, {91}, set(), Mock())

    def test_row_validation_rejects_optional_metadata_and_admin_ref_edges(self):
        token = "a" * 24
        base = {"uid": 7, "status": "pending", "username": None,
                "user_notified": False, "admins": {}}
        mutations = [
            {"created": float("nan")}, {"created": -1}, {"decided": float("inf")},
            {"decided": -0.1}, {"previous_count": True}, {"note": "n" * 161},
            {"note": 7}, {"admins": {"007": {"chat_id": 7, "message_id": 1,
                                                  "buttons_removed": False}}},
            {"admins": {"8": {"chat_id": 8, "message_id": 0,
                                "buttons_removed": False}}},
            {"admins": {"8": {"chat_id": 8, "message_id": 1,
                                "buttons_removed": False, "widget": 1}}},
        ]
        for change in mutations:
            with self.subTest(change=change):
                row = {**base, **change}
                state = {"version": 1, "current": {"7": token}, "requests": {token: row}}
                with self.assertRaises(ar.AccessRequestsError):
                    ar.AccessRequests._validate(state)

    def test_commit_failure_keeps_memory_and_cleans_temporary_file(self):
        before = self.store._state
        new_state = {"version": 1, "current": {}, "requests": {}}
        with patch.object(ar.os, "replace", side_effect=OSError("disk unavailable")):
            with self.assertRaises(ar.AccessRequestsError):
                self.store._commit(new_state)
        self.assertIs(self.store._state, before)
        self.assertFalse(self.path.exists())
        self.assertEqual(list(self.path.parent.iterdir()), [])

    async def test_request_rejects_non_private_mismatched_and_bot_users(self):
        variants = [
            SimpleNamespace(effective_user=None, effective_chat=SimpleNamespace(id=7, type="private")),
            SimpleNamespace(effective_user=SimpleNamespace(id=7, is_bot=False),
                            effective_chat=SimpleNamespace(id=8, type="private")),
            SimpleNamespace(effective_user=SimpleNamespace(id=7, is_bot=False),
                            effective_chat=SimpleNamespace(id=7, type="group")),
            SimpleNamespace(effective_user=SimpleNamespace(id=7, is_bot=True),
                            effective_chat=SimpleNamespace(id=7, type="private")),
        ]
        for update in variants:
            with self.subTest(update=update):
                self.assertFalse(await self.store.request(update, SimpleNamespace(bot=self.bot)))
        self.assertEqual(self.store._state["requests"], {})

    async def test_authorized_user_only_recovers_pending_notification(self):
        self.allowed.add(7)
        update = SimpleNamespace(effective_user=SimpleNamespace(id=7, is_bot=False),
                                 effective_chat=SimpleNamespace(id=7, type="private"))
        self.store._state["current"]["7"] = "b" * 24
        self.store._state["requests"]["b" * 24] = {
            "uid": 7, "username": None, "status": "approved", "user_notified": True,
            "admins": {}}
        with patch.object(self.store, "_deliver", new=AsyncMock()) as deliver:
            self.assertFalse(await self.store.request(update, SimpleNamespace(bot=self.bot)))
            deliver.assert_not_awaited()

    async def test_callback_rejects_non_access_and_missing_query(self):
        for query in (None, SimpleNamespace(data="other:callback"),
                      SimpleNamespace(data=object())):
            with self.subTest(query=query):
                result = await self.store.callback(SimpleNamespace(callback_query=query),
                                                   SimpleNamespace(bot=self.bot))
                self.assertFalse(result)
        self.assertEqual(self.store._state["requests"], {})

    async def test_callback_rejects_stale_token_missing_message_and_terminal_row(self):
        token = "c" * 24
        self.store._state["current"]["7"] = token
        self.store._state["requests"][token] = {"uid": 7, "username": None,
            "status": "declined", "user_notified": True, "admins": {"91":
            {"chat_id": 91, "message_id": 5, "buttons_removed": True}}}
        cases = [("access:approve:" + "d" * 24, SimpleNamespace(id=91),
                  SimpleNamespace(chat=SimpleNamespace(id=91), message_id=5)),
                 ("access:approve:" + token, SimpleNamespace(id=91), None),
                 ("access:approve:" + token, SimpleNamespace(id=91),
                  SimpleNamespace(chat=SimpleNamespace(id=91), message_id=5))]
        for data, actor, message in cases:
            query = SimpleNamespace(data=data, from_user=actor, message=message, answer=AsyncMock())
            with self.subTest(data=data, message=message):
                self.assertTrue(await self.store.callback(SimpleNamespace(callback_query=query),
                                                          SimpleNamespace(bot=self.bot)))
                query.answer.assert_awaited_once()
        self.grant.assert_not_called()
        self.assertEqual(self.store._state["requests"][token]["status"], "declined")

    async def test_send_failure_is_not_marked_delivered_then_recovery_retries(self):
        token = "e" * 24
        self.store._state["current"]["7"] = token
        self.store._state["requests"][token] = {"uid": 7, "username": None,
            "status": "pending", "user_notified": False, "admins": {}}
        sent = SimpleNamespace(message_id=44, is_widget=False)
        replies = [RuntimeError("admin offline"), RuntimeError("user offline"),
                   sent, SimpleNamespace(message_id=45, is_widget=False)]
        with patch.object(ar.cards, "send", new=AsyncMock(side_effect=replies)) as send:
            await self.store._deliver(self.bot, token, ar._Budget())
            self.assertNotIn("91", self.store._state["requests"][token]["admins"])
            await self.store.recover(self.bot)
        self.assertEqual(self.store._state["requests"][token]["admins"]["91"]["message_id"], 44)
        self.assertEqual(send.await_count, 4)


if __name__ == "__main__":
    unittest.main()
