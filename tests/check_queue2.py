import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import runtime_support
from task_queue import DownloadJob, DownloadManager, QueueFull


class Message:
    message_id = 99


def job(name, *, chat=1, owner=7, inline=None, size=None):
    item = DownloadJob(chat, name, "https://invalid/" + name, owner, Message(), size_hint=size)
    item.inline_message_id = inline
    return item


class RuntimeSupportTests(unittest.TestCase):
    def test_limits_accepts_only_bounded_integer_values(self):
        for cfg, expected in [
            ({}, (3, 15)),
            ({"download_concurrency": 1, "download_queue_limit": 1}, (1, 1)),
            ({"download_concurrency": 100, "download_queue_limit": 100}, (100, 100)),
        ]:
            with self.subTest(cfg=cfg):
                self.assertEqual(runtime_support.limits(cfg), expected)
        for cfg in [
            {"download_concurrency": 0, "download_queue_limit": 1},
            {"download_concurrency": 2, "download_queue_limit": 1},
            {"download_concurrency": True, "download_queue_limit": 2},
            {"download_concurrency": 1.0, "download_queue_limit": 2},
            {"download_concurrency": 1, "download_queue_limit": 101},
        ]:
            with self.subTest(cfg=cfg), self.assertRaises(ValueError):
                runtime_support.limits(cfg)

    def test_interval_and_parallel_limit_boundaries(self):
        mib = runtime_support.MIB
        for value, expected in [(0, 1.0), (mib - 1, 1.0), (mib, 1.5),
                                (10 * mib - 1, 1.5), (10 * mib, 2.0),
                                (100 * mib, 2.5)]:
            with self.subTest(value=value):
                self.assertEqual(runtime_support.interval(value), expected)
        for value, expected in [(None, 2), (0, 3), (10 * mib - 1, 3),
                                (10 * mib, 2), (50 * mib - 1, 2),
                                (50 * mib, 1)]:
            with self.subTest(value=value):
                self.assertEqual(runtime_support.parallel_limit(value), expected)

    def test_reap_work_removes_only_expired_real_directories(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            old = root / "job-old"
            fresh = root / "job-fresh"
            ignored = root / "other"
            old.mkdir(); fresh.mkdir(); ignored.mkdir()
            now = time.time()
            os.utime(old, (now - runtime_support.DAY - 1,) * 2)
            os.utime(fresh, (now,) * 2)
            with patch.object(runtime_support, "work_root", return_value=root):
                runtime_support.reap_work(now=now)
            self.assertFalse(old.exists())
            self.assertTrue(fresh.exists())
            self.assertTrue(ignored.exists())

    def test_reap_work_does_not_follow_symlink(self):
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as target:
            root, target = Path(root), Path(target)
            link = root / "job-link"
            link.symlink_to(target, target_is_directory=True)
            old = time.time() - runtime_support.DAY - 1
            os.utime(link, (old, old), follow_symlinks=False)
            with patch.object(runtime_support, "work_root", return_value=root):
                runtime_support.reap_work(now=time.time())
            self.assertTrue(link.is_symlink())
            self.assertTrue(target.exists())


class QueueBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        if getattr(self, "manager", None) is not None and self.manager.workers:
            await self.manager.shutdown()

    async def test_submit_uses_recent_size_hint_and_tracks_history(self):
        history = type("History", (), {"track": lambda self, item: setattr(self, "tracked", item)})()
        self.manager = DownloadManager(lambda _: asyncio.sleep(0), 1, 2, history=history)
        self.manager.metrics.history["known"] = (time.monotonic(), 1234)
        item = job("known")
        self.manager.submit(item)
        self.assertEqual(item.size_hint, 1234)
        self.assertIs(history.tracked, item)

    async def test_can_start_respects_active_size_parallel_limits(self):
        self.manager = DownloadManager(lambda _: asyncio.sleep(0), 3, 3)
        candidate = job("large", size=50 * runtime_support.MIB)
        self.manager.active[id(job("active"))] = job("active")
        self.manager.active[id(job("active2"))] = job("active2")
        self.assertFalse(self.manager._can_start(candidate))
        self.manager.active.clear()
        self.assertTrue(self.manager._can_start(candidate))

    async def test_cancel_inline_id_filter_does_not_cancel_other_inline_job(self):
        self.manager = DownloadManager(lambda _: asyncio.sleep(0), 1, 3)
        wanted = job("one", chat=None, inline="inline-1")
        other = job("two", chat=None, inline="inline-2")
        self.manager.submit(wanted); self.manager.submit(other)
        selected = self.manager.cancel(None, 7, inline_message_id="inline-1")
        self.assertEqual(selected, [wanted])
        self.assertTrue(wanted.cancel_event.is_set())
        self.assertFalse(other.cancel_event.is_set())
        self.assertIs(self.manager.find_inline("inline-2"), other)

    async def test_closing_rejects_submit_and_start_is_idempotent(self):
        self.manager = DownloadManager(lambda _: asyncio.sleep(0), 1, 1)
        self.manager.start(); self.manager.start()
        self.assertEqual(len(self.manager.workers), 1)
        await self.manager.shutdown()
        with self.assertRaises(QueueFull):
            self.manager.submit(job("after-close"))

    async def test_worker_failure_finishes_job_and_history(self):
        history = type("History", (), {})()
        history.track = lambda item: None
        history.finish = AsyncMock()

        async def broken(_):
            raise RuntimeError("expected test failure")

        self.manager = DownloadManager(broken, 1, 1, history=history)
        item = job("broken")
        self.manager.submit(item)
        self.manager.start()
        await asyncio.wait_for(self.manager.queue.join(), 1)
        self.assertEqual(item.state, "finished")
        self.assertEqual(item.outcome, "failed")
        history.finish.assert_awaited_once_with(item)
        self.assertEqual(self.manager.jobs, {})


if __name__ == "__main__":
    unittest.main()
