"""Release regression tests for SQLite history and Telegram file_id cache."""
import sqlite3
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import usage_history
from usage_history import CACHE_TTL_SECONDS, MAX_CACHE_ENTRIES, UsageHistory


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "history.sqlite3"
        self.store = UsageHistory(self.db_path)
        self.store.initialize()

    def tearDown(self):
        self.tempdir.cleanup()

    @staticmethod
    def part(file_id="file-id"):
        return {"file_id": file_id, "file_unique_id": "unique-id",
                "filename": "Banner.zip", "size": 1024}

    def test_history_persists_and_is_scoped_to_user(self):
        first = self.store.record_request(user_id=11, chat_id=11,
                                          banner_id="banner-a", title="Banner A", now=100)
        second = self.store.record_request(user_id=22, chat_id=22,
                                           banner_id="banner-b", title="Banner B", now=101)
        self.store.finish_request(first, status="completed", image_count=3,
                                  missing_images=0, cache_hit=True, now=102)

        reopened = UsageHistory(self.db_path)
        reopened.initialize()
        rows, more = reopened.list_user(11)
        self.assertFalse(more)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["banner_id"], "banner-a")
        self.assertEqual(rows[0]["status"], "completed")
        self.assertEqual(rows[0]["cache_hit"], 1)
        self.assertIsNone(reopened.get_user_request(first, 22))
        self.assertEqual(reopened.get_user_request(second, 22)["banner_id"], "banner-b")

    def test_restart_marks_queued_requests_interrupted(self):
        row_id = self.store.record_request(user_id=7, chat_id=7,
                                           banner_id="interrupted", title="Interrupted")
        UsageHistory(self.db_path).initialize()
        row = self.store.get_user_request(row_id, 7)
        self.assertEqual(row["status"], "interrupted")
        self.assertIsNotNone(row["finished_at"])

    def test_history_anchor_keeps_pages_stable(self):
        ids = [self.store.record_request(user_id=7, chat_id=7, banner_id=f"b-{n}",
                                         title=str(n), now=n) for n in range(10)]
        first, more = self.store.list_user(7, limit=3)
        self.assertTrue(more)
        self.assertEqual([row["id"] for row in first], ids[-1:-4:-1])
        anchor = first[0]["id"]
        self.store.record_request(user_id=7, chat_id=7, banner_id="new", title="new", now=20)
        second, _ = self.store.list_user(7, offset=3, limit=3, anchor=anchor)
        self.assertEqual([row["id"] for row in second], ids[-4:-7:-1])

    def test_file_cache_ttl_validation_and_compare_delete(self):
        self.store.save_cache(banner_id="banner-a", title="Banner A", image_count=2,
                              missing_images=0, parts=[self.part()], now=100)
        entry = self.store.get_cache("banner-a", now=101)
        self.assertEqual(entry["parts"][0]["file_id"], "file-id")
        self.store.save_cache(banner_id="banner-a", title="replacement", image_count=2,
                              missing_images=0, parts=[self.part("new-id")], now=102)
        self.store.delete_cache("banner-a", created_at=entry["created_at"])
        self.assertEqual(self.store.get_cache("banner-a", now=103)["parts"][0]["file_id"], "new-id")
        self.assertIsNone(self.store.get_cache("banner-a", now=102 + CACHE_TTL_SECONDS))

    def test_only_complete_downloads_are_cacheable(self):
        with self.assertRaises(ValueError):
            self.store.save_cache(banner_id="partial", title="Partial", image_count=1,
                                  missing_images=1, parts=[self.part()])
        invalid = self.part("https://attacker.example/file.zip")
        with self.assertRaises(ValueError):
            self.store.save_cache(banner_id="invalid", title="Invalid", image_count=1,
                                  missing_images=0, parts=[invalid])

    def test_lru_cache_bound(self):
        for index in range(MAX_CACHE_ENTRIES + 1):
            self.store.save_cache(banner_id=f"banner-{index}", title="Banner", image_count=1,
                                  missing_images=0, parts=[self.part()], now=1000 + index)
        with self.store._connect() as conn:
            count = conn.execute("SELECT count(*) FROM file_cache").fetchone()[0]
        self.assertEqual(count, MAX_CACHE_ENTRIES)
        self.assertIsNone(self.store.get_cache("banner-0", now=MAX_CACHE_ENTRIES + 1000))
        self.assertIsNotNone(self.store.get_cache(f"banner-{MAX_CACHE_ENTRIES}", now=MAX_CACHE_ENTRIES + 1000))

    def test_database_is_owner_only(self):
        self.assertEqual(self.db_path.stat().st_mode & 0o777, 0o600)
        with sqlite3.connect(self.db_path) as conn:
            names = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"usage_history", "file_cache"} <= names)

    def test_db_call_contains_unexpected_adapter_errors_without_swallowing_cancel(self):
        async def run():
            async def fail(*args, **kwargs):
                raise RuntimeError("unexpected adapter failure")

            with patch.object(usage_history.asyncio, "to_thread", fail):
                self.assertIsNone(await usage_history.db_call(lambda: None))

            async def cancel(*args, **kwargs):
                raise asyncio.CancelledError()

            with patch.object(usage_history.asyncio, "to_thread", cancel):
                with self.assertRaises(asyncio.CancelledError):
                    await usage_history.db_call(lambda: None)

        asyncio.run(run())

    def test_database_open_failure_is_contained_by_db_call(self):
        # This path is intentionally within this test's TemporaryDirectory; no
        # production database path is read or touched.
        broken = UsageHistory(Path(self.tempdir.name) / "absent-parent" / "history.sqlite3")
        async def run():
            self.assertIsNone(await usage_history.db_call(broken.get_cache, "banner-a"))
        asyncio.run(run())

    def test_cache_rejects_nonfinite_clock_values_and_corrupt_expiry(self):
        for bad_now in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(now=bad_now), self.assertRaises(ValueError):
                self.store.save_cache(banner_id="banner-a", title="A", image_count=1,
                                      missing_images=0, parts=[self.part()], now=bad_now)

        self.store.save_cache(banner_id="banner-a", title="A", image_count=1,
                              missing_images=0, parts=[self.part()], now=100)
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("UPDATE file_cache SET expires_at='NaN' WHERE banner_id='banner-a'")
        self.assertIsNone(self.store.get_cache("banner-a", now=101))
        with sqlite3.connect(self.db_path) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM file_cache").fetchone()[0], 0)

    def test_history_page_rejects_bool_and_negative_anchor(self):
        for kwargs in ({"offset": True}, {"limit": False}, {"anchor": -1},
                       {"anchor": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.store.list_user(1, **kwargs)


if __name__ == "__main__":
    unittest.main()
