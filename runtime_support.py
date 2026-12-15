"""Runtime limits, short-lived measurements and cleanup of Bot-owned workspaces."""
from collections import Counter, OrderedDict
import logging
from pathlib import Path
import shutil
import sys
import tempfile
import time

MIB = 1024 ** 2
DAY = 86400
log = logging.getLogger(__name__)


def limits(cfg):
    concurrency = cfg.get('download_concurrency', 3)
    capacity = cfg.get('download_queue_limit', 15)
    if type(concurrency) is not int or type(capacity) is not int or not 1 <= concurrency <= capacity <= 100:
        raise ValueError('Invalid download_concurrency/download_queue_limit')
    return concurrency, capacity


def interval(size):
    if size < MIB:
        return 1.0
    if size < 10 * MIB:
        return 1.5
    return 2.0 if size < 100 * MIB else 2.5


def parallel_limit(size):
    if size is None:
        return 2
    if size < 10 * MIB:
        return 3
    return 2 if size < 50 * MIB else 1


class RuntimeMetrics:
    def __init__(self):
        self.api = Counter()
        self.outcomes = Counter()
        self.transfer_bytes = 0
        self.download_seconds = 0.0
        self.history = OrderedDict()

    def remember(self, job, now):
        self.outcomes[job.outcome] += 1
        if job.transfer_seconds > 0:
            self.transfer_bytes += job.transfer_bytes
            self.download_seconds += job.transfer_seconds
        if job.delivery_complete and not job.cache_hit:
            self.history[job.banner_id] = (now, job.transfer_bytes)
            self.history.move_to_end(job.banner_id)
            while len(self.history) > 1024:
                self.history.popitem(last=False)

    def expire(self, now):
        while self.history and next(iter(self.history.values()))[0] <= now - DAY:
            self.history.popitem(last=False)

    def summary(self, manager):
        waiting = sum(j.state == 'queued' for j in manager.jobs.values())
        total = self.api['calls']
        try:
            import resource
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            memory = f'{rss / (MIB if sys.platform in ("darwin", "ios") else 1024):.1f} MiB'
        except (ImportError, AttributeError, OSError):
            memory = '系统未提供'
        speed = f'{self.transfer_bytes / MIB / self.download_seconds:.2f} MiB/s' if self.download_seconds else '暂无样本'
        return (f'等待 {waiting} · 处理中 {len(manager.jobs) - waiting} · 容量 {manager.max_jobs}\n'
                f'完成 {self.outcomes["completed"]} · 取消 {self.outcomes["cancelled"]} · 失败 {self.outcomes["failed"]}'
                f' · 送达未确认 {self.outcomes["unconfirmed"]}\n'
                f'平均下载速度 {speed} · 进程峰值内存 {memory}\n'
                f'Telegram API 调用 {total} · 失败 {self.api["errors"]}（{self.api["errors"] / max(total, 1):.1%}）')


def work_root():
    import os
    root = Path(tempfile.gettempdir()) / f'banner-bot-jobs-{os.getuid()}'
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    import stat
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError('Unsafe download work directory')
    return root


def reap_work(now=None):
    cutoff = (time.time() if now is None else now) - DAY
    for path in work_root().glob('job-*'):
        if not path.is_symlink() and path.is_dir() and path.stat().st_mtime < cutoff:
            try:
                shutil.rmtree(path)
            except OSError:
                log.warning('Cannot remove expired download directory')
