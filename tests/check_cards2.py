"""Supplemental branch tests for message_cards without network or bot.py."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import message_cards as cards
import message_ui as ui


def receipt(*, blocks=None, mid=9, chat_id=3, thread=None, markup=None):
    result = {"message_id": mid, "chat": {"id": chat_id},
              "rich_message": {"blocks": blocks if blocks is not None else [
                  {"type": "photo", "photo": [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]}]}}
    if thread is not None:
        result["message_thread_id"] = thread
    if markup is not None:
        result["reply_markup"] = markup
    return result


class ReceiptTests(unittest.TestCase):
    def test_receipt_acceptance_and_validation_matrix(self):
        good = receipt(thread=4)
        self.assertEqual(cards._progress_receipt(None, good, 3, thread_id=4, actions=[]), 9)
        for label, value, chat, mid, thread in [
            ("missing mapping", None, 3, None, None),
            ("wrong chat", receipt(chat_id=7), 3, None, None),
            ("boolean message id", receipt(mid=True), 3, None, None),
            ("wrong expected id", receipt(mid=10), 3, 9, None),
            ("wrong thread", receipt(thread=4), 3, None, 5),
            ("no blocks", receipt(blocks=[]), 3, None, None),
            ("no photo", receipt(blocks=[{"type": "text"}]), 3, None, None),
            ("empty photo sizes", receipt(blocks=[{"type": "photo", "photo": []}]), 3, None, None),
            ("bad markup", receipt(markup={"inline_keyboard": [[{"text": "x"}]]}), 3, None, None),
        ]:
            with self.subTest(label=label), self.assertRaises(cards.ProgressRenderUnconfirmed):
                cards._progress_receipt(None, value, chat, message_id=mid, thread_id=thread)

    def test_callbacks_must_appear_exactly_once_and_photo_must_be_valid(self):
        action = [{"data": "a"}]
        good = receipt(blocks=[{"type": "photo", "photo": [{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 1}]},
                              {"type": "buttons", "buttons": [{"callback_data": "a"}]}])
        self.assertEqual(cards._progress_receipt(None, good, 3, actions=action), 9)
        for sizes, callbacks in [([{"file_id": "f", "file_unique_id": "u", "width": 0, "height": 2}], ["a"]),
                                 ([{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 2}], []),
                                 ([{"file_id": "f", "file_unique_id": "u", "width": 1, "height": 2}], ["a", "a"])]:
            blocks = [{"type": "photo", "photo": sizes},
                      {"type": "buttons", "buttons": [{"callback_data": d} for d in callbacks]}]
            with self.subTest(sizes=sizes, callbacks=callbacks), self.assertRaises(cards.ProgressRenderUnconfirmed):
                cards._progress_receipt(None, receipt(blocks=blocks), 3, actions=action)

    def test_rejection_reason_classification(self):
        cases = [(cards.EndPointNotFound("missing"), "endpoint_unavailable"),
                 (cards.Forbidden("blocked"), "chat_forbidden"),
                 (cards.BadRequest("photos forbidden"), "photo_forbidden"),
                 (cards.BadRequest("rich not allowed"), "rich_forbidden"),
                 (cards.BadRequest("invalid entity"), "invalid_rich"),
                 (cards.BadRequest("other"), "bad_request")]
        for error, expected in cases:
            with self.subTest(error=str(error)):
                self.assertEqual(cards._rejection_reason(error), expected)


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_failure_notice_falls_back_and_swallows_second_rejection(self):
        bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=cards.BadRequest("rich unavailable")),
                              send_message=AsyncMock(side_effect=cards.Forbidden("no text")))
        await cards.progress_failure(bot, 3, "photo_forbidden", reply_to_message_id=8,
                                     message_thread_id=2, started=True)
        args = bot.send_message.await_args.kwargs
        self.assertEqual(args["reply_to_message_id"], 8)
        self.assertEqual(args["message_thread_id"], 2)
        self.assertIn("任务已停止", args["text"])

    async def test_progress_failure_does_not_swallow_unexpected_errors(self):
        bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=RuntimeError("transport")),
                              send_message=AsyncMock())
        with self.assertRaises(RuntimeError):
            await cards.progress_failure(bot, 3, "bad_request")

    async def test_static_widget_success_and_decline_branches(self):
        c = ui.card("简短")
        bot = SimpleNamespace(do_api_request=AsyncMock(return_value={"message_id": 12}))
        with patch.object(cards, "fits_height", return_value=True), patch.object(cards, "widget_html", return_value="x"):
            result = await cards._try_static_widget(bot, 3, c, "private", None, 8, 2)
        self.assertTrue(result.is_widget)
        data = bot.do_api_request.await_args.kwargs["api_kwargs"]
        self.assertEqual(data["reply_parameters"], {"message_id": 8})
        self.assertEqual(data["message_thread_id"], 2)
        for chat_type, rich, height in [("group", False, True), ("private", True, True), ("private", False, False)]:
            with self.subTest(chat=chat_type, rich=rich, height=height):
                content = ui.card("x", prefer_rich=rich)
                bot.do_api_request.reset_mock()
                with patch.object(cards, "fits_height", return_value=height), patch.object(cards, "widget_html", return_value="x"):
                    result = await cards._try_static_widget(bot, 3, content, chat_type, None, None, None)
                self.assertIsNone(result)
                bot.do_api_request.assert_not_awaited()

    async def test_static_widget_explicit_rejection_declines_but_unexpected_error_escapes(self):
        c = ui.card("x")
        with patch.object(cards, "fits_height", return_value=True), patch.object(cards, "widget_html", return_value="x"):
            bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=cards.EndPointNotFound("missing")))
            self.assertIsNone(await cards._try_static_widget(bot, 3, c, "private", None, None, None))
            bot.do_api_request.side_effect = RuntimeError("unknown")
            with self.assertRaises(RuntimeError):
                await cards._try_static_widget(bot, 3, c, "private", None, None, None)

    async def test_static_widget_requires_confirmed_message_receipt(self):
        c = ui.card("x")
        with patch.object(cards, "fits_height", return_value=True), patch.object(cards, "widget_html", return_value="x"):
            for response in ({}, {"message_id": 0}, {"message_id": True},
                             {"message_id": 12, "chat": {"id": 4}}):
                bot = SimpleNamespace(do_api_request=AsyncMock(return_value=response))
                with self.subTest(response=response), self.assertRaises(cards.ProgressRenderUnconfirmed):
                    await cards._try_static_widget(bot, 3, c, "private", None, None, None)

    async def test_card_message_refresh_reply_delete_and_edit_state(self):
        bot = SimpleNamespace(delete_message=AsyncMock(), do_api_request=AsyncMock(return_value=True))
        old = ui.card("old")
        msg = cards.CardMessage(bot, 3, 9, old, is_widget=True)
        await msg.edit_text(ui.card("new"))
        self.assertEqual(msg.content, "<b>new</b>")
        await msg.refresh()
        bot.do_api_request.return_value = {"message_id": 10}
        await msg.reply_text(ui.card("reply"))
        await msg.delete()
        bot.delete_message.assert_awaited_once_with(chat_id=3, message_id=9)
        self.assertEqual(msg.get_bot(), bot)

    async def test_rich_edit_progress_confirms_and_rethrows_non_matching_error(self):
        content = ui.queued("x", "id")
        ok = receipt(mid=9)
        ok["rich_message"]["blocks"].append({"type": "buttons", "buttons": [{"callback_data": "card:job:cancel"}]})
        bot = SimpleNamespace(do_api_request=AsyncMock(return_value=ok))
        await cards.edit(bot, 3, 9, content, is_rich=True)
        bot.do_api_request.side_effect = cards.BadRequest("not editable")
        with self.assertRaises(cards.ProgressRenderRejected):
            await cards.edit(bot, 3, 9, content, is_rich=True)


if __name__ == "__main__":
    unittest.main()
