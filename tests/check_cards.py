"""Offline regression coverage for card formatting and transport branches."""
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import message_cards as cards
import message_ui as ui


class MessageUiTests(unittest.TestCase):
    def test_plain_text_escapes_and_removes_control_emoji_and_path(self):
        value = ui.text("<b>hi</b> 😀 /tmp/private/file.zip\x01")
        self.assertNotIn("<b>", value)
        self.assertNotIn("😀", value)
        self.assertNotIn("private", value)
        self.assertNotIn("\x01", value)

    def test_utf16_clipping_does_not_split_surrogate_pair(self):
        clipped = ui.text("ab😀cd", 3)
        self.assertEqual(clipped, "ab…")

    def test_unknown_commands_rejected_and_actions_deduped(self):
        with self.assertRaises(ValueError):
            ui.command("not-a-command")
        c = ui.card("title", actions=[ui.command("help"), ui.command("help")])
        self.assertEqual([a["command"] for a in c.actions], ["help"])

    def test_explicit_row_only_groups_adjacent_buttons(self):
        actions = [{"row": "x"}, {"row": "x"}, {}, {"row": "x"}]
        self.assertEqual([len(row) for row in ui.action_rows(actions)], [2, 1, 1])

    def test_private_welcome_and_admin_action_visibility(self):
        private = ui.welcome(private=True, is_admin=True)
        names = [a.get("command") for a in private.actions]
        self.assertIn("history", names)
        self.assertIn("mychats", names)
        self.assertIn("admin", names)
        public = ui.welcome(private=False)
        self.assertNotIn("history", [a.get("command") for a in public.actions])

    def test_history_empty_and_completed_partial_retries(self):
        empty = ui.history_page([], page=0, anchor=0, has_more=False)
        self.assertIn("还没有下载记录", str(empty))
        row = {"id": 7, "status": "completed", "missing_images": 2, "cache_hit": False,
               "title": "A", "banner_id": "b/1", "requested_at": 0}
        page = ui.history_page([row], page=0, anchor=0, has_more=True)
        self.assertIn("部分完成", str(page))
        self.assertIn("card:history:get:7", [a.get("callback_data") for a in page.actions])
        self.assertIn("card:history:page:1:0", [a.get("callback_data") for a in page.actions])

    def test_allowlist_bounds_and_empty_page(self):
        page = ui.allowlist_page("用户", [], 0, kind="users", total=0)
        self.assertIn("暂无", str(page))
        with self.assertRaises(ValueError):
            ui.allowlist_page("用户", [], 1, kind="users", total=0)
        with self.assertRaises(ValueError):
            ui.allowlist_page("用户", [], 0, kind="users", page_size=0)

    def test_mult_part_caption_validates_indices_and_reports_partial(self):
        result = ui.download_caption("x", "id", 2, 1, 1024, 2, 3)
        self.assertIn("部分下载完成", str(result))
        self.assertIn("第 2/3 包", str(result))
        with self.assertRaises(ValueError):
            ui.download_caption("x", "id", 2, 0, 1024, 0, 3)

    def test_progress_values_are_finite_clamped_and_cleaned(self):
        self.assertEqual(ui.stage_percent(float("nan")), "0")
        self.assertEqual(ui.stage_percent(999), "100")
        p = ui.download_progress("x", "id", -2, "", filename="/tmp/a.zip")
        self.assertEqual(p.progress["percent"], 0)
        self.assertNotIn("/tmp", p.progress["filename"])

    def test_widget_state_is_json_safe_and_compacted_by_utf8_bytes(self):
        c = ui.card("标题", "细节" * 300, actions=[ui.command("help")])
        state = json.loads(cards.compact_state(c))
        self.assertLessEqual(len(cards._json(state).encode("utf-8")), 1024)
        self.assertLessEqual(len(state["detail"]), len("细节" * 300))

    def test_widget_url_policy_and_callback_byte_limit(self):
        self.assertTrue(cards._widget_url("https://t.me/example"))
        self.assertFalse(cards._widget_url("http://t.me/example"))
        self.assertFalse(cards._widget_url("https://u:p@example.org"))
        self.assertIsNone(cards._data({"callback_data": "😀" * 17}))


class CardTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_static_widget_negative_response_falls_back_to_rich(self):
        bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=cards.BadRequest("rejected")))
        # prefer_rich skips static Widget; exercise explicit fallback separately by stubbing preflight.
        c = ui.card("title", "short")
        with patch.object(cards, "_try_static_widget", new=AsyncMock(return_value=None)), \
             patch.object(cards, "rich_call", new=AsyncMock(return_value={"message_id": 8})):
            result = await cards.send(bot, 1, c)
        self.assertEqual(result.message_id, 8)

    async def test_static_rich_failure_uses_legacy_html_but_forbidden_propagates(self):
        c = ui.card("title")
        bot = SimpleNamespace(do_api_request=AsyncMock())
        with patch.object(cards, "_try_static_widget", new=AsyncMock(return_value=None)), \
             patch.object(cards, "rich_call", new=AsyncMock(side_effect=cards.BadRequest("bad"))), \
             patch.object(cards, "keyboard", return_value=None):
            bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=3))
            sent = await cards.send(bot, 1, c)
        self.assertEqual(sent.message_id, 3)
        with patch.object(cards, "_try_static_widget", new=AsyncMock(return_value=None)), \
             patch.object(cards, "rich_call", new=AsyncMock(side_effect=cards.Forbidden("no"))):
            with self.assertRaises(cards.Forbidden):
                await cards.send(bot, 1, c)

    async def test_progress_send_requires_valid_photo_receipt(self):
        c = ui.queued("x", "id")
        bot = SimpleNamespace(do_api_request=AsyncMock())
        bad = {"message_id": 4, "chat": {"id": 1}, "rich_message": {"blocks": []}}
        with patch.object(cards, "rich_call", new=AsyncMock(return_value=bad)):
            with self.assertRaises(cards.ProgressRenderUnconfirmed):
                await cards.send(bot, 1, c)

    async def test_answer_widget_caps_utf8_payload(self):
        bot = SimpleNamespace(do_api_request=AsyncMock(return_value=True))
        await cards.answer_widget(bot, "q", "界" * 1000, ok=False)
        payload = json.loads(bot.do_api_request.await_args.kwargs["api_kwargs"]["data"])
        self.assertFalse(payload["ok"])
        self.assertLessEqual(len(cards._json(payload).encode("utf-8")), 1024)

    async def test_widget_legacy_edit_ignores_only_not_modified(self):
        bot = SimpleNamespace(do_api_request=AsyncMock(side_effect=cards.BadRequest("message is not modified")),
                              edit_message_reply_markup=AsyncMock())
        await cards.edit(bot, 1, 2, ui.card("x", prefer_rich=True), is_widget=True)
        bot.do_api_request.side_effect = cards.BadRequest("bad markup")
        with self.assertRaises(cards.BadRequest):
            await cards.edit(bot, 1, 2, ui.card("x", prefer_rich=True), is_widget=True)


if __name__ == "__main__":
    unittest.main()
