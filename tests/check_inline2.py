import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import inline_protocol as ip


def receipt(**changes):
    value = {"chat": {"id": -9, "type": "channel"}, "message_id": 12,
             "has_protected_content": True, "forward_origin": None,
             "sender_chat": {"id": -9, "type": "channel"},
             "photo": [{"width": 20, "height": 10, "file_id": "fid_ok",
                        "file_unique_id": "unique_ok"}]}
    value.update(changes)
    return value


class ReceiptTests(unittest.TestCase):
    def test_photo_ack_valid_and_bad_receipts(self):
        bot = SimpleNamespace(id=77)
        good = receipt()
        self.assertEqual(ip._photo_ack(bot, good, -9, (20, 10), {}), (12, "fid_ok"))
        cases = [
            ("wrong chat", {"chat": {"id": -8, "type": "channel"}}),
            ("duplicate message", {"message_id": 4}),
            ("unprotected", {"has_protected_content": False}),
            ("no author", {"sender_chat": None}),
            ("bad sender", {"sender_chat": {"id": -8, "type": "channel"}}),
            ("no photos", {"photo": []}),
            ("bad photo type", {"photo": [dict(good["photo"][0], width=True)]}),
            ("bad file id", {"photo": [dict(good["photo"][0], file_id="https://x")]}),
            ("size mismatch", {"photo": [dict(good["photo"][0], width=19)]}),
        ]
        for name, change in cases:
            with self.subTest(name=name):
                with self.assertRaises(ip.InlineEditUnconfirmed):
                    ip._photo_ack(bot, receipt(**change), -9, (20, 10), {4: None})

    def test_file_id_and_private_chat_strict_types(self):
        for value, expected in [("a_9-Z", True), ("", False), ("https://x", False),
                                ("x" * 513, False), (None, False)]:
            with self.subTest(value=repr(value)[:12]):
                self.assertIs(ip._file_id(value), expected)
        self.assertFalse(ip._private_channel({"id": -9, "type": "channel", "username": "pub"}, -9))
        self.assertTrue(ip._private_channel({"id": -9, "type": "channel"}, -9))


class StatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_text_edit_stores_snapshot_only_on_ack(self):
        bot = SimpleNamespace(edit_message_text=AsyncMock(return_value=True))
        status = ip.InlineStatus(bot, "opaque-id")
        self.assertTrue(await status.edit_text("first"))
        self.assertEqual(status._last["text"], "first")
        self.assertTrue(await status.refresh())
        self.assertEqual(bot.edit_message_text.await_count, 2)
        bot.edit_message_text.return_value = False
        with self.assertRaises(ip.InlineEditUnconfirmed):
            await status.edit_text("not acked")
        self.assertIsNone(status._last)

    async def test_text_refresh_unmodified_and_unconfirmed(self):
        bot = SimpleNamespace(edit_message_text=AsyncMock(return_value=True))
        status = ip.InlineStatus(bot, "opaque-id")
        self.assertFalse(await status.refresh())
        await status.edit_text("x")
        bot.edit_message_text.side_effect = ip.BadRequest("Message is not modified: same")
        self.assertTrue(await status.refresh())
        bot.edit_message_text.side_effect = None
        bot.edit_message_text.return_value = None
        with self.assertRaises(ip.InlineEditUnconfirmed):
            await status.edit_text("y")
        self.assertIsNone(status._last)

    async def test_text_edits_serialize_and_refresh_snapshot_tracks_last_ack(self):
        entered = __import__("asyncio").Event()
        release = __import__("asyncio").Event()
        calls = []

        async def edit(**payload):
            calls.append(payload["text"])
            if payload["text"] == "first":
                entered.set()
                await release.wait()
            return True

        bot = SimpleNamespace(edit_message_text=AsyncMock(side_effect=edit))
        status = ip.InlineStatus(bot, "opaque")
        first = __import__("asyncio").create_task(status.edit_text("first"))
        await entered.wait()
        second = __import__("asyncio").create_task(status.edit_text("second"))
        await __import__("asyncio").sleep(0)
        self.assertEqual(calls, ["first"])
        release.set()
        await __import__("asyncio").gather(first, second)
        self.assertEqual(calls, ["first", "second"])
        self.assertEqual(status._last["text"], "second")
        await status.refresh()
        self.assertEqual(calls[-1], "second")

    async def test_reject_unsafe_edit_arguments_and_parse_mode(self):
        status = ip.InlineStatus(SimpleNamespace(edit_message_text=AsyncMock()), "opaque")
        with self.assertRaises(TypeError):
            await status.edit_text("x", chat_id=1)
        with self.assertRaises(ValueError):
            await status.edit_text("x", parse_mode="Markdown")

    async def test_rich_refresh_failure_keeps_retry_blocked(self):
        bot = SimpleNamespace(get_chat=AsyncMock(return_value={"id": -9, "type": "channel"}))
        status = ip.InlineStatus(bot, "opaque", storage_chat_id=-9)
        with patch.object(ip.pv, "rich_payload", return_value=({"html": "hello"}, None)), \
             patch.object(ip, "rich_call", new=AsyncMock(return_value=True)) as call:
            self.assertTrue(await status.edit_text(SimpleNamespace(progress=None)))
            call.side_effect = RuntimeError("unknown")
            with self.assertRaises(RuntimeError):
                await status.refresh()
            self.assertFalse(await status.refresh())


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_operate_refresh_and_cancel_paths(self):
        job = SimpleNamespace(chat_id=None, owner_id=3, inline_message_id="mid",
                              status_message=SimpleNamespace(inline_id="mid", message_id="mid",
                                  refresh=AsyncMock(), edit_text=AsyncMock()),
                              state="running", cancel_event=SimpleNamespace(is_set=lambda: False),
                              delivery_complete=False, status_sealed=False, upload_started=False,
                              status_lock=__import__("asyncio").Lock(), banner_id="b")
        manager = SimpleNamespace(find_inline=Mock(return_value=job),
                                  cancel=Mock(return_value=[job]))
        ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"download_manager": manager}))
        for data in (ip.REFRESH, ip.CANCEL):
            click = SimpleNamespace(data=data, inline_message_id="mid", message=None,
                                    from_user=SimpleNamespace(id=3, is_bot=False), answer=AsyncMock())
            with self.subTest(data=data):
                await ip._operate(click, ctx, allowed=lambda _: True, label=str)
        job.status_message.refresh.assert_awaited_once()
        job.status_message.edit_text.assert_awaited_once()
        manager.cancel.assert_called_once_with(None, 3, inline_message_id="mid", banner_id="b", admin=False)

    async def test_callback_reply_start_and_unknown_routes(self):
        chosen, callback = ip.make_inline_handlers(allowed=lambda _: True, extract=lambda x:x,
                                                    identify=lambda x:x, label=str, enqueue=AsyncMock())
        click = SimpleNamespace(data=ip.REPLY + "bad", from_user=SimpleNamespace(id=3, is_bot=False),
                                inline_message_id="mid", message=None, answer=AsyncMock())
        context = SimpleNamespace(application=SimpleNamespace(bot_data={}))
        await callback.callback(SimpleNamespace(callback_query=click), context)
        self.assertIn("过期", click.answer.await_args.kwargs["text"])
        click.data = "unknown:"
        await callback.callback(SimpleNamespace(callback_query=click), context)
        self.assertIn("不支持", click.answer.await_args.kwargs["text"])
        self.assertEqual(chosen.pattern.pattern, ip.TOKEN.pattern)

    async def test_handler_filter_separates_inline_and_chat_cards(self):
        _, handler = ip.make_inline_handlers(allowed=lambda _: True, extract=str, identify=str, label=str)
        def update(data, mid=None, message=None):
            query = SimpleNamespace(data=data, inline_message_id=mid, message=message, game_short_name=None)
            return ip.Update(1, callback_query=query)
        self.assertTrue(handler.check_update(update("inl:any")))
        self.assertFalse(handler.check_update(update("card:x", message=SimpleNamespace(via_bot=None))))
        self.assertTrue(handler.check_update(update("card:x", message=SimpleNamespace(via_bot=object()))))


if __name__ == "__main__":
    unittest.main()
