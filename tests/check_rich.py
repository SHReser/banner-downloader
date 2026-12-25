import asyncio
import json
import struct
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

import progress_view as pv
import rich_delivery as rd


class ProgressViewTests(unittest.TestCase):
    def test_percent_clamps_and_nonfinite_or_bad_values_become_zero(self):
        for value, expected in [("150", 100), (-8, 0), (float("nan"), 0), (float("inf"), 0), (object(), 0)]:
            with self.subTest(value=repr(value)):
                self.assertEqual(pv._safe_percent({"percent": value}), expected)

    def test_state_uses_utf8_budget_and_fallbacks_for_missing_progress(self):
        content = SimpleNamespace(progress={"banner": " <危险> ", "percent": 42.6, "detail": "界" * 900})
        encoded = pv.state(content, [{"text": "取消", "data": "card:job:cancel"}])
        self.assertLessEqual(len(encoded.encode()), 1024)
        state = json.loads(encoded)
        self.assertEqual(state["progress"], 42.6)
        self.assertEqual(state["title"], "<危险>")
        self.assertEqual(state["actions"][0]["data"], "card:job:cancel")
        self.assertIsNone(json.loads(pv.state(SimpleNamespace(progress=None)))["progress"])

    def test_widget_serializes_user_text_as_data(self):
        html = pv.widget_html(SimpleNamespace(progress={"detail": "</script><x>", "percent": 1}))
        self.assertNotIn("</script><x>", html)
        self.assertIn("\\u003c/script\\u003e", html)
        self.assertIn("TelegramWidget.ready()", html)

    def test_rich_payload_static_and_progress_shapes(self):
        static, image = pv.rich_payload(SimpleNamespace(progress=None, rich_html="<b>Hello</b>"))
        self.assertIsNone(image)
        self.assertEqual(static["html"], "<b>Hello</b>")
        rich, image = pv.rich_payload(SimpleNamespace(progress={"percent": 0, "filename": "x.zip"}))
        self.assertIn("tg://photo?id=progress_bar", rich["html"])
        self.assertTrue(image.startswith(bytes([137, 80, 78, 71])))
        self.assertEqual(struct.unpack(">IIBBBBB", image[16:29])[:3], (800, 48, 8))

    def test_plain_and_static_body_escape_markup(self):
        self.assertEqual(pv._plain("<p>one</p><p>two &amp; three</p>"), "one two & three")
        body = pv._static_body("&lt;title&gt;\nhello & goodbye")
        self.assertIn("&lt;title&gt;", body)
        self.assertIn("hello &amp; goodbye", body)


class RichDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def test_parts_rejects_empty_oversized_sequence_and_zero_byte(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "empty.zip"
            p.touch()
            for paths in ([], [p]):
                with self.subTest(paths=paths), self.assertRaises(ValueError):
                    rd._parts(paths)
            with self.assertRaises(ValueError):
                rd._parts([p] * (rd.bundle.MAX_PARTS + 1))

    def test_parts_accepts_regular_file_and_snapshots_metadata(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "one.zip"
            p.write_bytes(b"zip")
            paths, metadata = rd._parts([p])
            self.assertEqual(paths, (p,))
            self.assertEqual(metadata, (("one.zip", 3),))

    def test_clear_rejection_is_narrow_and_normalizes_punctuation(self):
        self.assertTrue(rd._clear_edit_rejection(Exception("Bad Request: Message can’t be edited.")))
        self.assertTrue(rd._clear_edit_rejection(Exception("message_to_edit_not_found")))
        self.assertFalse(rd._clear_edit_rejection(Exception("network timeout")))
        self.assertFalse(rd._clear_edit_rejection(Exception("message is not modified")))

    async def test_cancel_and_ambiguous_routes_fail_before_delivery(self):
        job = SimpleNamespace(cancel_event=SimpleNamespace(is_set=lambda: True), banner_id="sample-abcd", chat_id=7, inline_message_id=None)
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "a.zip"
            p.write_bytes(b"a")
            with self.assertRaises(asyncio.CancelledError):
                await rd.deliver(SimpleNamespace(), job, [p], title="t", image_count=0, missing_images=0)
            job.cancel_event = SimpleNamespace(is_set=lambda: False)
            job.chat_id = 0
            with self.assertRaisesRegex(ValueError, "Expected either"):
                await rd.deliver(SimpleNamespace(), job, [p], title="t", image_count=0, missing_images=0)

    async def test_cleanup_attempts_all_ids_in_reverse_after_failure(self):
        bot = SimpleNamespace(delete_message=AsyncMock(side_effect=[RuntimeError("no"), True]))
        await rd._discard(bot, -123, [10, 11])
        self.assertEqual([call.kwargs["message_id"] for call in bot.delete_message.await_args_list], [11, 10])

    async def test_cached_banner_mismatch_rejects_before_claim(self):
        job = SimpleNamespace(cancel_event=SimpleNamespace(is_set=lambda: False), banner_id="wanted")
        with self.assertRaisesRegex(ValueError, "does not match"):
            await rd.deliver_cached(SimpleNamespace(), job, {"banner_id": "other"})

if __name__ == "__main__":
    unittest.main()
