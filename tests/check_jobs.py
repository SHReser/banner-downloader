import asyncio
import unittest

from task_queue import DownloadJob, DownloadManager, QueueFull


class _Message:
    message_id = 1


def make_job(name, *, chat_id=10):
    return DownloadJob(chat_id, name, "https://example.invalid/" + name, 7, _Message())


class DownloadManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        if getattr(self, "manager", None) is not None and self.manager.workers:
            await self.manager.shutdown()

    async def test_submit_deduplicates_and_enforces_capacity(self):
        async def processor(job):
            await asyncio.sleep(0)

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2)
        first, created = self.manager.submit(make_job("same"))
        duplicate, again = self.manager.submit(make_job("same"))
        self.assertTrue(created)
        self.assertFalse(again)
        self.assertIs(first, duplicate)
        self.manager.submit(make_job("other"))
        with self.assertRaises(QueueFull):
            self.manager.submit(make_job("full"))

    async def test_cancel_queued_job_removes_tombstone_and_records_cancelled(self):
        started = asyncio.Event()

        async def processor(job):
            started.set()

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=3)
        job = make_job("queued")
        self.manager.submit(job)
        selected = self.manager.cancel(job.chat_id, job.owner_id, banner_id=job.banner_id)
        self.assertEqual(selected, [job])
        self.assertEqual(job.state, "cancelled")
        self.assertNotIn(job.key, self.manager.jobs)
        self.manager.start()
        await asyncio.sleep(0)
        self.assertFalse(started.is_set())

    async def test_worker_marks_completed_only_after_delivery_ack(self):
        async def processor(job):
            job.delivery_complete = True

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2)
        job = make_job("done")
        self.manager.submit(job)
        self.manager.start()
        await self.manager.queue.join()
        self.assertEqual(job.state, "finished")
        self.assertEqual(job.outcome, "completed")
        self.assertNotIn(job.key, self.manager.jobs)

    async def test_worker_marks_unconfirmed_when_upload_was_started(self):
        async def processor(job):
            job.upload_started = True
            job.delivery_unconfirmed = True

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2)
        job = make_job("partial")
        self.manager.submit(job)
        self.manager.start()
        await self.manager.queue.join()
        self.assertEqual(job.outcome, "unconfirmed")

    async def test_running_cancel_sets_event_and_stops_processor(self):
        entered = asyncio.Event()
        released = asyncio.Event()

        async def processor(job):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                released.set()
                raise

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2)
        job = make_job("running")
        self.manager.submit(job)
        self.manager.start()
        await asyncio.wait_for(entered.wait(), 1)
        selected = self.manager.cancel(job.chat_id, job.owner_id, banner_id=job.banner_id)
        self.assertEqual(selected, [job])
        await asyncio.wait_for(released.wait(), 1)
        await self.manager.queue.join()
        self.assertTrue(job.cancel_event.is_set())
        self.assertEqual(job.state, "cancelled")
        self.assertEqual(job.outcome, "cancelled")

    async def test_non_owner_cannot_cancel_job_but_admin_can(self):
        async def processor(job):
            await asyncio.sleep(0.1)

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2)
        job = make_job("owner")
        self.manager.submit(job)
        self.assertEqual(self.manager.cancel(job.chat_id, 999, banner_id=job.banner_id), [])
        self.assertIn(job.key, self.manager.jobs)
        selected = self.manager.cancel(job.chat_id, 999, admin=True, banner_id=job.banner_id)
        self.assertEqual(selected, [job])

    async def test_shutdown_cancels_queued_and_running_jobs(self):
        entered = asyncio.Event()

        async def processor(job):
            entered.set()
            await asyncio.Event().wait()

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=3)
        running = make_job("shutdown-running")
        queued = make_job("shutdown-queued")
        self.manager.submit(running)
        self.manager.submit(queued)
        self.manager.start()
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(self.manager.shutdown(), 1)
        self.assertTrue(running.cancel_event.is_set())
        self.assertTrue(queued.cancel_event.is_set())
        self.assertEqual(self.manager.active, {})
        self.assertEqual(self.manager.workers, [])
        self.assertEqual(self.manager.jobs, {})

    async def test_history_failure_does_not_kill_worker_or_block_next_job(self):
        class History:
            def track(self, item):
                pass

            async def finish(self, item):
                if item.banner_id == "history-fails":
                    raise RuntimeError("history unavailable")

        processed = []

        async def processor(item):
            processed.append(item.banner_id)

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=2, history=History())
        first = make_job("history-fails")
        second = make_job("still-runs")
        self.manager.submit(first)
        self.manager.submit(second)
        self.manager.start()
        await asyncio.wait_for(self.manager.queue.join(), 1)
        self.assertEqual(processed, ["history-fails", "still-runs"])
        self.assertEqual(self.manager.active, {})
        self.assertEqual(self.manager.jobs, {})

    async def test_concurrent_shutdown_waiters_observe_completion(self):
        async def processor(item):
            await asyncio.Event().wait()

        self.manager = DownloadManager(processor, concurrency=1, max_jobs=1)
        item = make_job("shutdown-once")
        self.manager.submit(item)
        self.manager.start()
        await asyncio.sleep(0)
        await asyncio.gather(self.manager.shutdown(timeout=1), self.manager.shutdown(timeout=1))
        self.assertTrue(self.manager.closing)
        self.assertEqual(self.manager.workers, [])
        self.assertEqual(self.manager.jobs, {})


if __name__ == "__main__":
    unittest.main()
