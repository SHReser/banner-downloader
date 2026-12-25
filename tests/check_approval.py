import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import access_requests
import admin_requests


class Message:
    def __init__(self, chat_id, message_id, *, widget=False):
        self.chat = SimpleNamespace(id=chat_id)
        self.message_id = message_id
        self.is_widget = widget
        self.is_rich = False


def update_for(uid, *, callback=None, message=None, chat_type="private"):
    user = SimpleNamespace(id=uid, username="u", is_bot=False)
    chat = SimpleNamespace(id=uid, type=chat_type)
    return SimpleNamespace(effective_user=user, effective_chat=chat,
                           callback_query=callback, effective_message=message)


class ApprovalStateTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.allowed = set()
        self.grants = []

        def grant(uid):
            self.grants.append(uid)
            self.allowed.add(uid)

        self.store = access_requests.AccessRequests(
            Path(self.tmp.name) / "access.json", {99}, self.allowed, grant)
        self.bot = SimpleNamespace()

    def tearDown(self):
        self.tmp.cleanup()

    async def _pending(self, uid=7):
        admin_message = Message(99, 123)
        sent = [admin_message, Message(uid, 124)]
        async def send(*args, **kwargs):
            return sent.pop(0)
        update = update_for(uid)
        with patch.object(access_requests.cards, "send", new=AsyncMock(side_effect=send)):
            self.assertTrue(await self.store.request(update, SimpleNamespace(bot=self.bot)))
        token = self.store._state["current"][str(uid)]
        return token, admin_message

    async def test_request_persists_pending_and_notifies(self):
        token, _ = await self._pending()
        row = self.store._state["requests"][token]
        self.assertEqual(row["status"], "pending")
        self.assertTrue(row["user_notified"])
        self.assertEqual(row["admins"]["99"]["message_id"], 123)

    async def test_unauthorized_callback_is_acknowledged_without_mutation(self):
        token, msg = await self._pending()
        query = SimpleNamespace(data="access:approve:" + token,
                                from_user=SimpleNamespace(id=8), message=msg,
                                answer=AsyncMock())
        update = SimpleNamespace(callback_query=query)
        with patch.object(access_requests.cards, "edit", new=AsyncMock()):
            result = await self.store.callback(update, SimpleNamespace(bot=self.bot))
        self.assertTrue(result)
        self.assertEqual(self.store._state["requests"][token]["status"], "pending")
        query.answer.assert_awaited_once()

    async def test_approval_callback_grants_and_marks_buttons(self):
        token, msg = await self._pending()
        query = SimpleNamespace(data="access:approve:" + token,
                                from_user=SimpleNamespace(id=99), message=msg,
                                answer=AsyncMock())
        update = SimpleNamespace(callback_query=query)
        with (patch.object(access_requests.cards, "edit", new=AsyncMock()),
              patch.object(access_requests.cards, "send", new=AsyncMock(return_value=Message(7, 125)))):
            await self.store.callback(update, SimpleNamespace(bot=self.bot))
        row = self.store._state["requests"][token]
        self.assertEqual(row["status"], "approved")
        self.assertEqual(self.grants, [7])
        self.assertTrue(row["admins"]["99"]["buttons_removed"])
        self.assertTrue(row["user_notified"])

    async def test_failed_grant_leaves_durable_approving_for_recovery(self):
        token, msg = await self._pending()
        def fail(uid):
            raise OSError("config write failed")
        self.store.grant_user = fail
        query = SimpleNamespace(data="access:approve:" + token,
                                from_user=SimpleNamespace(id=99), message=msg,
                                answer=AsyncMock())
        with patch.object(access_requests.cards, "edit", new=AsyncMock()):
            await self.store.callback(SimpleNamespace(callback_query=query),
                                      SimpleNamespace(bot=self.bot))
        self.assertEqual(self.store._state["requests"][token]["status"], "approving")
        query.answer.assert_awaited()

    async def test_recover_retries_unsent_user_notification(self):
        token, _ = await self._pending()
        row = self.store._state["requests"][token]
        self.store._change(token, status="declined", user_notified=False)
        with (patch.object(access_requests.cards, "edit", new=AsyncMock()),
              patch.object(access_requests.cards, "send", new=AsyncMock(return_value=Message(7, 126)))):
            attempted = await self.store.recover(self.bot)
        self.assertGreaterEqual(attempted, 1)
        self.assertTrue(self.store._state["requests"][token]["user_notified"])


class ReviewDeskTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_preview_does_not_change_state(self):
        store = SimpleNamespace(admin_ids={99}, _state={"requests": {}}, _lock=asyncio.Lock())
        desk = admin_requests.ReviewDesk(store)
        desk.previews[99] = {"nonce": "abc", "mid": 10, "until": 0, "tokens": [], "name": "approve_all"}
        q = SimpleNamespace(data="review:abc", message=Message(99, 10), answer=AsyncMock())
        update = SimpleNamespace(callback_query=q, effective_chat=SimpleNamespace(id=99, type="private"),
                                 effective_user=SimpleNamespace(id=99))
        await desk.confirm(update, SimpleNamespace(bot=SimpleNamespace()))
        q.answer.assert_awaited_once()
        self.assertIn(99, desk.previews)


if __name__ == "__main__":
    unittest.main()
