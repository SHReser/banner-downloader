"""Offline branch characterization for usage history and runtime metrics."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import usage_history
import runtime_support


class UsageHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = usage_history.UsageHistory(Path(self.tmp.name) / "history.sqlite3")
        self.db.initialize()

    @staticmethod
    def parts():
        return [{"file_id": "file-id_1", "file_unique_id": "unique-1",
                 "filename": "part.zip", "size": 1}]

    def record(self, uid=11, banner="banner-a", when=10):
        return self.db.record_request(user_id=uid, chat_id=None, banner_id=banner,
                                      title="Title", now=when)

    def test_finish_only_transitions_queued_and_empty_title_preserves_old(self):
        row = self.record()
        self.db.finish_request(row, status="completed", image_count=3, title="", now=12)
        first = self.db.get_user_request(row, 11)
        self.assertEqual((first["status"], first["title"], first["finished_at"]),
                         ("completed", "Title", 12.0))
        self.db.finish_request(row, status="failed", now=13)
        second = self.db.get_user_request(row, 11)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["finished_at"], 12.0)

    def test_invalid_status_rejected_and_null_id_is_noop(self):
        with self.assertRaises(ValueError):
            self.db.finish_request(1, status="queued")
        self.assertIsNone(self.db.finish_request(None, status="queued"))

    def test_restart_marks_queued_interrupted_but_preserves_finished(self):
        queued = self.record()
        done = self.record(uid=12, banner="b")
        self.db.finish_request(done, status="cancelled", now=11)
        self.db.initialize()
        self.assertEqual(self.db.get_user_request(queued, 11)["status"], "interrupted")
        self.assertEqual(self.db.get_user_request(done, 12)["status"], "cancelled")

    def test_pagination_anchor_excludes_new_rows_and_validates_limits(self):
        old = [self.record(banner=str(i), when=i) for i in range(3)]
        anchor = old[-1]
        self.record(banner="new")
        rows, more = self.db.list_user(11, limit=2, anchor=anchor)
        self.assertEqual([r["id"] for r in rows], [anchor, old[1]])
        self.assertTrue(more)
        for offset, limit in ((-1, 1), (0, 0), (0, 51)):
            with self.assertRaises(ValueError):
                self.db.list_user(11, offset=offset, limit=limit)

    def test_cache_hit_refreshes_last_used_and_expiry_boundary_deletes(self):
        self.db.save_cache(banner_id="x", title="X", image_count=2,
                           missing_images=0, parts=self.parts(), now=100)
        got = self.db.get_cache("x", now=101)
        self.assertEqual(got["parts"], self.parts())
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("select last_used_at from file_cache").fetchone()[0], 101)
        self.assertIsNone(self.db.get_cache("x", now=100 + usage_history.CACHE_TTL_SECONDS))

    def test_corrupt_cache_is_deleted(self):
        self.db.save_cache(banner_id="x", title="X", image_count=2,
                           missing_images=0, parts=self.parts(), now=100)
        with self.db._connect() as conn:
            conn.execute("update file_cache set parts_json='not-json'")
        self.assertIsNone(self.db.get_cache("x", now=101))
        with self.db._connect() as conn:
            self.assertEqual(conn.execute("select count(*) from file_cache").fetchone()[0], 0)

    def test_cache_validation_rejects_partial_or_malformed_parts(self):
        bad_parts = ([], [{"file_id": "bad token", "file_unique_id": "u",
                           "filename": "a.zip", "size": 1}],
                     [{"file_id": "f", "file_unique_id": "u",
                       "filename": "a.zip", "size": True}],
                     [{"file_id": "f", "file_unique_id": "u",
                       "filename": "../a.zip", "size": 1}])
        for parts in bad_parts:
            with self.subTest(parts=parts), self.assertRaises(ValueError):
                self.db.save_cache(banner_id="x", title="X", image_count=1,
                                   missing_images=0, parts=parts, now=100)

    def test_compare_and_delete_keeps_replacement(self):
        self.db.save_cache(banner_id="x", title="old", image_count=1,
                           missing_images=0, parts=self.parts(), now=100)
        self.db.save_cache(banner_id="x", title="new", image_count=1,
                           missing_images=0, parts=self.parts(), now=200)
        self.db.delete_cache("x", created_at=100)
        self.assertEqual(self.db.get_cache("x", now=201)["title"], "new")

    def test_db_call_converts_expected_failures_to_none(self):
        async def run():
            async def fail(*args, **kwargs):
                raise OSError("offline")
            with patch.object(usage_history.asyncio, "to_thread", fail):
                self.assertIsNone(await usage_history.db_call(lambda: None))
            async def bad(*args, **kwargs):
                raise ValueError("bad")
            with patch.object(usage_history.asyncio, "to_thread", bad):
                self.assertIsNone(await usage_history.db_call(lambda: None))
        asyncio.run(run())


class RuntimeMetricsTests(unittest.TestCase):
    @staticmethod
    def job(**overrides):
        values = dict(outcome="completed", transfer_seconds=2.0, transfer_bytes=8,
                      delivery_complete=True, cache_hit=False, banner_id="a")
        values.update(overrides)
        return type("Job", (), values)()

    def test_history_only_tracks_delivered_noncache_and_expires_boundary(self):
        metrics = runtime_support.RuntimeMetrics()
        metrics.remember(self.job(), 0)
        metrics.remember(self.job(banner_id="cache", cache_hit=True), 1)
        metrics.remember(self.job(banner_id="partial", delivery_complete=False), 2)
        self.assertEqual(list(metrics.history), ["a"])
        metrics.expire(runtime_support.DAY)
        self.assertEqual(len(metrics.history), 0)

    def test_summary_reports_waiting_speed_and_api_error_ratio(self):
        metrics = runtime_support.RuntimeMetrics()
        manager = type("Manager", (), {"jobs": {
            1: type("J", (), {"state": "queued"})(),
            2: type("J", (), {"state": "running"})()}, "max_jobs": 5})()
        text = metrics.summary(manager)
        self.assertIn("等待 1 · 处理中 1 · 容量 5", text)
        self.assertIn("暂无样本", text)
        metrics.api.update(calls=4, errors=1)
        self.assertIn("25.0%", metrics.summary(manager))

    def test_limit_edges_and_size_thresholds(self):
        self.assertEqual(runtime_support.limits({}), (3, 15))
        for cfg in ({"download_concurrency": True},
                    {"download_concurrency": 4, "download_queue_limit": 3},
                    {"download_concurrency": 1, "download_queue_limit": 101}):
            with self.assertRaises(ValueError):
                runtime_support.limits(cfg)
        self.assertEqual(runtime_support.interval(runtime_support.MIB), 1.5)
        self.assertEqual(runtime_support.interval(100 * runtime_support.MIB), 2.5)
        self.assertEqual(runtime_support.parallel_limit(None), 2)
        self.assertEqual(runtime_support.parallel_limit(50 * runtime_support.MIB), 1)


if __name__ == "__main__":
    unittest.main()
