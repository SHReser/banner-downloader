"""Bounded, event-loop-owned download scheduling; no Telegram dependency."""
import asyncio
from dataclasses import dataclass, field
import logging
import threading
import time
from runtime_support import RuntimeMetrics, parallel_limit
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


class QueueFull(Exception):
    pass


@dataclass
class DownloadJob:
    chat_id: int | None
    banner_id: str
    banner_url: str
    owner_id: int | None
    status_message: Any
    reply_to_message_id: int | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    state: str = "queued"
    upload_started: bool = False
    sent_parts: int = 0
    total_parts: int = 1
    message_thread_id: int | None = None
    delivery_complete: bool = False
    delivery_message_id: int | str | None = None
    status_sealed: bool = False
    status_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    pending_inline_marker: Any = None
    inline_message_id: str | None = None
    storage_chat_id: int | None = None

    history_start: asyncio.Task | None = field(default=None, repr=False)
    history_source: str = "link"
    cache_hit: bool = False
    cache_parts: tuple = field(default=(), repr=False)
    result_title: str = ""
    image_count: int | None = None
    missing_images: int | None = None
    delivery_unconfirmed: bool = False
    size_hint: int | None = None
    transfer_bytes: int = 0
    transfer_seconds: float = 0.0
    outcome: str = 'failed'

    @property
    def key(self):
        if self.inline_message_id is not None:
            return 'inline', self.inline_message_id
        return self.chat_id, self.banner_id


class DownloadManager:
    def __init__(self, processor: Callable[[DownloadJob], Awaitable[None]], concurrency=3,
                 max_jobs=15, *, history=None):
        if concurrency < 1 or max_jobs < concurrency:
            raise ValueError("Invalid queue limits")
        self.processor = processor
        self.history = history
        self._pending_history = set()
        self.concurrency = concurrency
        self.max_jobs = max_jobs
        self.jobs: dict[tuple[int | str, str], DownloadJob] = {}
        self.queue: asyncio.Queue = asyncio.Queue()
        self.workers: list[asyncio.Task] = []
        self.closing = False
        self.metrics = RuntimeMetrics()
        self.changed = asyncio.Condition()
        self.active = {}
        self._shutdown_lock = asyncio.Lock()

    def start(self):
        if self.workers or self.closing:
            return
        self.workers = [asyncio.create_task(self._worker(), name=f"banner-worker-{i}") for i in range(self.concurrency)]

    def find(self, chat_id, banner_id):
        return self.jobs.get((chat_id, banner_id))

    def find_inline(self, inline_message_id):
        return self.jobs.get(('inline', inline_message_id))

    def submit(self, job):
        # There are no awaits between checking the key and reserving the slot.
        existing = self.jobs.get(job.key)
        if existing:
            return existing, False
        if self.closing or len(self.jobs) >= self.max_jobs:
            raise QueueFull()
        self.metrics.expire(time.monotonic())
        previous = self.metrics.history.get(job.banner_id)
        if job.size_hint is None and previous:
            job.size_hint = previous[1]
        if self.history is not None:
            self.history.track(job)
        self.jobs[job.key] = job
        self.queue.put_nowait(job)
        return job, True

    def cancel(self, chat_id, owner_id, *, admin=False, banner_id=None, inline_message_id=None):
        selected = []
        for job in list(self.jobs.values()):
            if job.inline_message_id != inline_message_id:
                continue
            if job.chat_id != chat_id or (banner_id is not None and job.banner_id != banner_id):
                continue
            if not admin and job.owner_id != owner_id:
                continue
            if job.delivery_complete or job.state in ('cancelling', 'cancelled', 'finished'):
                continue
            selected.append(job)
            job.cancel_event.set()
            if job.task is not None and not job.task.done():
                job.state = "cancelling"
                job.task.cancel()
                try:
                    asyncio.get_running_loop().create_task(self._wake())
                except RuntimeError:
                    pass
            else:
                job.state = job.outcome = 'cancelled'
                self.metrics.remember(job, time.monotonic())
                # Cancel is synchronous. These jobs never reach the worker's result hook.
                if self.history is not None:
                    self._history_task(job)
                if self.jobs.get(job.key) is job:
                    del self.jobs[job.key]
        if selected:
            try:
                asyncio.get_running_loop().create_task(self._wake())
            except RuntimeError:
                pass
        # Remove queued tombstones so cancellation frees bounded physical storage.
        pending = []
        while True:
            try:
                item = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self.queue.task_done()
            if item is None or not item.cancel_event.is_set():
                pending.append(item)
        for item in pending:
            self.queue.put_nowait(item)
        return selected

    async def _wake(self):
        async with self.changed:
            self.changed.notify_all()

    async def _finish_history(self, job):
        if self.history is None:
            return
        try:
            await self.history.finish(job)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning('Usage history write failed for completed job')

    def _history_task(self, job):
        """Start one durable history finalization and retain it until done."""
        task = asyncio.create_task(self._finish_history(job))
        self._pending_history.add(task)
        task.add_done_callback(self._pending_history.discard)
        return task

    async def _await_history(self, job):
        task = self._history_task(job)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # Keep the write pending for shutdown instead of abandoning it.
            return

    def _can_start(self, job):
        if job.cancel_event.is_set():
            return True
        def limit(item):
            size = item.size_hint
            if item.transfer_bytes:
                size = max(item.transfer_bytes, size or 0)
                if item.size_hint is None and size < 10 * 1024 ** 2:
                    return 2
            return parallel_limit(size)
        allowed = min([self.concurrency, limit(job), *(limit(item) for item in self.active.values())])
        return len(self.active) < allowed

    async def _worker(self):
        while True:
            job = await self.queue.get()
            try:
                if job is None:
                    return
                async with self.changed:
                    await self.changed.wait_for(lambda: self._can_start(job))
                    if self.closing or job.cancel_event.is_set():
                        if job.state != 'cancelled':  # shutdown, not an already recorded queue cancellation
                            job.state = job.outcome = 'cancelled'
                            self.metrics.remember(job, time.monotonic())
                        continue
                    self.active[id(job)] = job
                    self.changed.notify_all()
                job.state = "running"
                logger.debug('Download worker started, active=%d', len(self.active))
                job.task = asyncio.create_task(self.processor(job))
                try:
                    await job.task
                except asyncio.CancelledError:
                    # Job cancellation is expected; the worker remains available.
                    if asyncio.current_task().cancelling():
                        raise
                except Exception:
                    logger.warning("Download worker failed")
                finally:
                    job.state = "cancelled" if job.cancel_event.is_set() else "finished"
                    if job.delivery_complete:
                        job.outcome = 'completed'
                    elif job.delivery_unconfirmed:
                        job.outcome = 'unconfirmed'
                    elif job.cancel_event.is_set() and not getattr(job, 'progress_error', None):
                        job.outcome = 'cancelled'
                    self.metrics.remember(job, time.monotonic())
                    async with self.changed:
                        self.active.pop(id(job), None)
                        self.changed.notify_all()
            finally:
                try:
                    if job is not None and self.jobs.get(job.key) is job:
                        del self.jobs[job.key]
                        await self._await_history(job)
                finally:
                    self.queue.task_done()

    async def shutdown(self, timeout=30):
        # Concurrent shutdown callers must observe the same completed teardown.
        async with self._shutdown_lock:
            if self.closing and not self.workers:
                return
            self.closing = True
            deadline = time.monotonic() + max(0.1, float(timeout))
            for job in list(self.jobs.values()):
                if job.delivery_complete:
                    continue
                job.cancel_event.set()
                if job.task is not None and not job.task.done() and job.state != "cancelling":
                    job.state = "cancelling"
                    job.task.cancel()
                # Wake workers waiting for size/concurrency admission, including
                # jobs whose processor task has not been created yet.
                await self._wake()
            for _ in self.workers:
                self.queue.put_nowait(None)
            workers = list(self.workers)
            if workers:
                try:
                    await asyncio.wait_for(asyncio.gather(*workers, return_exceptions=True),
                                           max(0.01, deadline - time.monotonic()))
                except asyncio.TimeoutError:
                    logger.error('Download workers did not stop before shutdown deadline')
                    for worker in workers:
                        if not worker.done():
                            worker.cancel()
                    # A processor may suppress cancellation. Never turn the
                    # documented timeout into an unbounded second gather.
                    try:
                        await asyncio.wait_for(asyncio.gather(*workers, return_exceptions=True), 0.05)
                    except asyncio.TimeoutError:
                        logger.error('Cancelled download workers remain pending')
            if self._pending_history:
                remaining = max(0.01, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(asyncio.gather(*tuple(self._pending_history), return_exceptions=True), remaining)
                except asyncio.TimeoutError:
                    logger.error('Usage history writes did not stop before shutdown deadline')
            self.workers[:] = [worker for worker in self.workers if not worker.done()]
            if not self.workers:
                self.jobs.clear()
