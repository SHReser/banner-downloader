import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import inline_protocol as ip


class StoreTests(unittest.TestCase):
    def test_owner_token_expiry_and_capacity(self):
        now = [10.0]
        store = ip._Store(ttl=3, max_requests=1, clock=lambda: now[0])
        token = store.issue(7, "banner")
        self.assertRegex(token, ip.TOKEN)
        self.assertEqual(store.lookup(token, 7).banner, "banner")
        self.assertIsNone(store.lookup(token, 8))
        self.assertIsNone(store.issue(9, "other"))
        now[0] = 13.0
        self.assertIsNone(store.lookup(token, 7))
        self.assertIsNotNone(store.issue(9, "other"))

    def test_claim_replay_and_reply_binding(self):
        store = ip._Store(ttl=10, max_claims=2)
        t = store.issue(1, "x", reply_mode=True)
        self.assertTrue(store.claim_reply(t, -10, 4))
        self.assertFalse(store.claim_reply(t, -10, 4))
        self.assertFalse(store.claim_reply(t, -10, 5))
        self.assertFalse(store.claim("opaque"))  # full capacity

    def test_token_validation_and_bad_owner(self):
        store = ip._Store()
        token = store.issue(2, "x")
        self.assertIsNone(store.lookup(token + "!", 2))
        self.assertIsNone(store.lookup(token, True))
        self.assertIsNone(ip._owner(SimpleNamespace(from_user=SimpleNamespace(id=True)), lambda _: True))


class AnswerTests(unittest.IsolatedAsyncioTestCase):
    async def test_answer_empty_denied_and_no_storage_start_button(self):
        q = SimpleNamespace(query="", from_user=SimpleNamespace(id=3, is_bot=False), answer=AsyncMock())
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        await ip.answer(SimpleNamespace(inline_query=q), ctx, allowed=lambda _: True, extract=Mock(),
                        identify=Mock(), label=str, reply_mode=False)
        self.assertEqual(q.answer.await_args.args[0], [])
        q.query = "banner"
        await ip.answer(SimpleNamespace(inline_query=q), ctx, allowed=lambda _: False, extract=lambda x:x,
                        identify=lambda x:x, label=str, reply_mode=False)
        self.assertEqual(q.answer.await_args.args[0], [])
        await ip.answer(SimpleNamespace(inline_query=q), ctx, allowed=lambda _: True, extract=lambda x:x,
                        identify=lambda x:x, label=str, reply_mode=False)
        result = q.answer.await_args.args[0][0]
        self.assertEqual(result.input_message_content.message_text, ip.NO_STORAGE)
        self.assertEqual(result.reply_markup.inline_keyboard[0][0].callback_data, ip.DONE_HELP)


class CallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_rejects_wrong_owner_before_enqueue(self):
        enqueue = AsyncMock(return_value=True)
        bot_data = {}
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data=bot_data), bot=Mock())
        store = ip._store(ctx)
        token = store.issue(5, "banner", reply_mode=False)
        click = SimpleNamespace(from_user=SimpleNamespace(id=6, is_bot=False), inline_message_id="opaque",
                                message=None, answer=AsyncMock())
        await ip._start(click, ctx, token, chosen=False, allowed=lambda _: True, extract=lambda x:x,
                        identify=lambda x:x, label=str, enqueue=enqueue)
        enqueue.assert_not_awaited()
        click.answer.assert_awaited()

    async def test_start_claim_is_one_shot_even_after_queue_full(self):
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"inline_storage_chat_id": -1}), bot=Mock())
        token = ip._store(ctx).issue(5, "banner", reply_mode=False)
        click = SimpleNamespace(from_user=SimpleNamespace(id=5, is_bot=False), inline_message_id="opaque",
                                message=None, answer=AsyncMock())
        status = AsyncMock()
        with patch.object(ip, "InlineStatus", return_value=status), patch.object(ip.ui, "queued", return_value="queued"), patch.object(ip, "DownloadJob"):
            async def full(job, context):
                raise ip.QueueFull()
            hooks = dict(chosen=False, allowed=lambda _: True, extract=lambda x:x, identify=lambda x:x,
                         label=str, enqueue=full)
            await ip._start(click, ctx, token, **hooks)
            await ip._start(click, ctx, token, **hooks)
        self.assertEqual(status.edit_text.await_count, 2)  # initial status + queue-full notice only

    async def test_ack_does_not_retry_telegram_error(self):
        click = SimpleNamespace(answer=AsyncMock(side_effect=ip.TelegramError("offline")))
        await ip._ack(click, "x")
        self.assertEqual(click.answer.await_count, 1)


if __name__ == "__main__":
    unittest.main()
