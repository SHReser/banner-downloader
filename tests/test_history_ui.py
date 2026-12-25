"""History view tests for Rich Messages and plain-text fallbacks."""
import unittest

import message_ui as ui
import progress_view


class HistoryViewTests(unittest.TestCase):
    def setUp(self):
        self.records = [
            {"id": 51, "banner_id": "mission-abcd", "title": "A < Banner",
             "requested_at": 1_700_000_000, "status": "completed",
             "cache_hit": 1, "missing_images": 0},
            {"id": 50, "banner_id": "other-efgh", "title": "Other",
             "requested_at": 1_699_999_000, "status": "failed",
             "cache_hit": 0, "missing_images": None},
        ]

    def test_history_rows_have_owner_bound_retry_callbacks(self):
        card = ui.history_page(self.records, page=0, anchor=51, has_more=True)
        callbacks = [action["callback_data"] for action in card.actions
                     if action.get("callback_data", "").startswith("card:history:get:")]
        self.assertEqual(callbacks, ["card:history:get:51", "card:history:get:50"])
        labels = [action["text"] for action in card.actions]
        self.assertTrue(any("再次获取" in label for label in labels))
        self.assertTrue(any("重试" in label for label in labels))
        self.assertTrue(any(action.get("callback_data") == "card:history:page:1:51"
                            for action in card.actions))

    def test_rich_and_fallback_rendering_are_safe(self):
        card = ui.history_page(self.records, page=0, anchor=51, has_more=False)
        action = next(a for a in card.actions if a.get("callback_data") == "card:history:get:51")
        rendered = progress_view._rich_text(
            card, [{"data": action["callback_data"], "text": action["text"]}])
        self.assertIn("<table striped compact>", rendered)
        self.assertIn("tg-time", rendered)
        self.assertIn("card:history:get:51", rendered)
        self.assertIn("A &lt; Banner", rendered)
        self.assertNotIn("<table", str(card))
        self.assertNotIn("<tg-time", str(card))

    def test_empty_history_offers_navigation(self):
        card = ui.history_page([], page=0, anchor=0, has_more=False)
        self.assertIn("还没有下载记录", str(card))
        self.assertTrue(any(a.get("command") == "start" for a in card.actions))

    def test_allowlist_page_rejects_unsafe_identity_urls(self):
        card = ui.allowlist_page(
            "用户", [{"id": 1, "label": "<b>恶意</b>",
                       "url": "javascript:alert(1)"}], 0, kind="users")
        self.assertNotIn("javascript:", str(card))
        self.assertNotIn("<a href=", str(card))
        self.assertIn("&lt;b&gt;恶意&lt;/b&gt;", str(card))
        self.assertFalse(any(action.get("url") for action in card.actions))


if __name__ == "__main__":
    unittest.main()
