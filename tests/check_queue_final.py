import asyncio
import time
import unittest

from task_queue import DownloadJob, DownloadManager


class Message:
    message_id = 1


class QueueFinalTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_returns_at_deadline_when_processor_suppresses_cancel(self):
        started = asyncio.Event()
        release = asyncio.Event()

        async def processor(job):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()

        manager = DownloadManager(processor, concurrency=1, max_jobs=1)
        job = DownloadJob(1, "deadline", "https://example.invalid/deadline", 7, Message())
        manager.submit(job)
        manager.start()
        await asyncio.wait_for(started.wait(), 1)
        began = time.monotonic()
        await asyncio.wait_for(manager.shutdown(timeout=0.05), 0.25)
        self.assertLess(time.monotonic() - began, 0.25)
        release.set()
        await asyncio.sleep(0.05)
        if manager.workers:
            await manager.shutdown(timeout=0.5)

if __name__ == "__main__":
    unittest.main()
