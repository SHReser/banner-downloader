"""Persistent usage records and short-lived Telegram file_id cache."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any

CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
MAX_CACHE_ENTRIES = 512
HISTORY_PAGE_SIZE = 8
MAX_PARTS = 50
MAX_PART_BYTES = 48 * 1024 * 1024
_FILE_TOKEN = re.compile(r'[A-Za-z0-9_=-]{1,1024}')


async def db_call(operation, *args, **kwargs):
    """Run a history operation off-loop without letting it kill job processing."""
    try:
        return await asyncio.to_thread(operation, *args, **kwargs)
    # Keep cancellation visible to the caller (CancelledError is not an Exception),
    # but contain unexpected adapter/row/conversion failures just like SQLite errors.
    except Exception as exc:
        logging.getLogger(__name__).warning('History operation %s failed: %s',
                                            getattr(operation, '__name__', type(operation).__name__),
                                            type(exc).__name__)
        return None


def _timestamp(value: float | None) -> float:
    """Normalize clock inputs and reject NaN/infinity before they reach SQLite."""
    stamp = time.time() if value is None else float(value)
    if not math.isfinite(stamp):
        raise ValueError('Invalid timestamp')
    return stamp


class UsageHistory:
    """Small SQLite store; ZIP content remains on Telegram, not on this server."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._start_lock = asyncio.Lock()

    async def _record(self, **fields):
        # SQLite row IDs are the pagination cursor. Preserve the queue's submission order.
        async with self._start_lock:
            return await db_call(self.record_request, **fields)

    def track(self, job):
        if job.owner_id is not None:
            job.history_start = asyncio.create_task(self._record(
                user_id=job.owner_id, chat_id=job.chat_id,
                banner_id=job.banner_id, title=job.result_title or job.banner_id,
                source=job.history_source, now=time.time()))

    async def finish(self, job):
        if job.history_start is None:
            return
        row_id = await job.history_start
        if row_id is not None:
            await db_call(self.finish_request, row_id, status=job.outcome,
                          title=job.result_title, image_count=job.image_count,
                          missing_images=job.missing_images, cache_hit=job.cache_hit,
                          delivery_message_id=(job.delivery_message_id
                                               if type(job.delivery_message_id) is int else None))

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=5.0)) as conn, conn:
            conn.row_factory = sqlite3.Row
            yield conn

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Create the database privately before SQLite creates any journal files.
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS usage_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    chat_id INTEGER,
                    banner_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'link',
                    status TEXT NOT NULL DEFAULT 'queued',
                    requested_at REAL NOT NULL,
                    finished_at REAL,
                    image_count INTEGER,
                    missing_images INTEGER,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    delivery_message_id INTEGER
                );
                CREATE INDEX IF NOT EXISTS usage_history_user_id
                    ON usage_history(user_id, id DESC);
                CREATE TABLE IF NOT EXISTS file_cache (
                    banner_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    image_count INTEGER NOT NULL,
                    missing_images INTEGER NOT NULL,
                    parts_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS file_cache_expiry
                    ON file_cache(expires_at);
            """)
            # One poller owns each bot database. Never replay unfinished deliveries on restart.
            now = time.time()
            conn.execute("UPDATE usage_history SET status='interrupted',finished_at=? "
                         "WHERE status='queued'", (now,))
            conn.execute('DELETE FROM file_cache WHERE expires_at<=?', (now,))

    def record_request(self, *, user_id: int, chat_id: int | None, banner_id: str,
                       title: str, source: str = "link", now: float | None = None) -> int:
        created = _timestamp(now)
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO usage_history(user_id,chat_id,banner_id,title,source,status,requested_at) "
                "VALUES(?,?,?,?,?,'queued',?)",
                (int(user_id), chat_id, str(banner_id), str(title), str(source), created),
            )
            return int(cursor.lastrowid)

    def finish_request(self, history_id: int | None, *, status: str,
                       image_count: int | None = None, missing_images: int | None = None,
                       cache_hit: bool = False, delivery_message_id: int | None = None, title: str = '',
                       now: float | None = None) -> None:
        if history_id is None:
            return
        if status not in {'completed', 'failed', 'cancelled', 'unconfirmed'}:
            raise ValueError("Invalid history status")
        finished = _timestamp(now)
        with self._connect() as conn:
            conn.execute(
                "UPDATE usage_history SET status=?,finished_at=?,image_count=?,missing_images=?,"
                "cache_hit=?,delivery_message_id=?,title=COALESCE(NULLIF(?,''),title) "
                "WHERE id=? AND status='queued'",
                (status, finished, image_count, missing_images, int(cache_hit),
                 delivery_message_id, title, int(history_id)),
            )

    def _validated_parts(self, parts: Any) -> list[dict[str, Any]] | None:
        if not isinstance(parts, (list, tuple)) or not 1 <= len(parts) <= MAX_PARTS:
            return None
        checked = []
        for part in parts:
            if not isinstance(part, dict):
                return None
            file_id = part.get("file_id")
            unique_id = part.get("file_unique_id")
            filename = part.get("filename")
            size = part.get("size")
            if (not isinstance(file_id, str) or not _FILE_TOKEN.fullmatch(file_id)
                    or not isinstance(unique_id, str) or not _FILE_TOKEN.fullmatch(unique_id)
                    or not isinstance(filename, str) or not 1 <= len(filename) <= 255
                    or not filename.lower().endswith('.zip') or '/' in filename or '\\' in filename
                    or type(size) is not int or not 0 < size <= MAX_PART_BYTES):
                return None
            checked.append({"file_id": file_id, "file_unique_id": unique_id,
                            "filename": filename, "size": size})
        return checked

    def get_cache(self, banner_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        current = _timestamp(now)
        with self._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute("SELECT * FROM file_cache WHERE banner_id=?", (str(banner_id),)).fetchone()
            if row is None:
                return None
            try:
                created_at, expires_at = row['created_at'], row['expires_at']
                if (type(created_at) not in (int, float) or not math.isfinite(created_at)
                        or type(expires_at) not in (int, float) or not math.isfinite(expires_at)
                        or expires_at <= created_at):
                    raise ValueError("Invalid cache timestamps")
                if expires_at <= current:
                    conn.execute("DELETE FROM file_cache WHERE banner_id=?", (str(banner_id),))
                    return None
                parts = self._validated_parts(json.loads(row["parts_json"]))
                image_count, missing_images = row['image_count'], row['missing_images']
                if (parts is None or type(image_count) is not int or image_count <= 0
                        or type(missing_images) is not int or missing_images != 0
                        or not isinstance(row['title'], str) or not row['title'].strip()):
                    raise ValueError("Invalid cache entry")
            except (TypeError, ValueError, RecursionError):
                conn.execute("DELETE FROM file_cache WHERE banner_id=?", (str(banner_id),))
                return None
            conn.execute("UPDATE file_cache SET last_used_at=? WHERE banner_id=?",
                         (current, str(banner_id)))
            return {"banner_id": str(banner_id), "title": row["title"],
                    "image_count": image_count, "missing_images": missing_images,
                    "parts": parts, "created_at": created_at,
                    "expires_at": expires_at}

    def save_cache(self, *, banner_id: str, title: str, image_count: int,
                   missing_images: int, parts: Any, now: float | None = None) -> None:
        checked = self._validated_parts(parts)
        if (not isinstance(banner_id, str) or not banner_id or not isinstance(title, str) or not title.strip()
                or type(image_count) is not int or image_count <= 0
                or type(missing_images) is not int or missing_images != 0 or checked is None):
            raise ValueError("Invalid Telegram file cache entry")
        current = _timestamp(now)
        if not math.isfinite(current + CACHE_TTL_SECONDS):
            raise ValueError('Invalid cache expiry')
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO file_cache(banner_id,title,image_count,missing_images,parts_json,"
                "created_at,last_used_at,expires_at) VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(banner_id) DO UPDATE SET title=excluded.title,"
                "image_count=excluded.image_count,missing_images=excluded.missing_images,"
                "parts_json=excluded.parts_json,created_at=excluded.created_at,"
                "last_used_at=excluded.last_used_at,expires_at=excluded.expires_at",
                (banner_id, title, image_count, missing_images,
                 json.dumps(checked, ensure_ascii=False, separators=(",", ":")),
                 current, current, current + CACHE_TTL_SECONDS),
            )
            conn.execute("DELETE FROM file_cache WHERE expires_at<=?", (current,))
            conn.execute(
                "DELETE FROM file_cache WHERE banner_id IN (SELECT banner_id FROM file_cache "
                "ORDER BY last_used_at DESC,banner_id LIMIT -1 OFFSET ?)",
                (MAX_CACHE_ENTRIES,),
            )

    def delete_cache(self, banner_id: str, *, created_at: float) -> None:
        # A second job may have replaced this entry while the first awaited Telegram.
        created_at = _timestamp(created_at)
        with self._connect() as conn:
            conn.execute('DELETE FROM file_cache WHERE banner_id=? AND created_at=?', (banner_id, created_at))

    def list_user(self, user_id: int, *, offset: int = 0, limit: int = HISTORY_PAGE_SIZE,
                  anchor: int = 0) -> tuple[list[dict[str, Any]], bool]:
        if (type(offset) is not int or type(limit) is not int or type(anchor) is not int
                or offset < 0 or limit < 1 or limit > 50 or anchor < 0):
            raise ValueError("Invalid history page")
        # Keep page boundaries stable when a tap adds a new request at the top.
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT id, banner_id, title, requested_at, status, cache_hit, missing_images '
                'FROM usage_history WHERE user_id=? AND id<=? ORDER BY id DESC LIMIT ? OFFSET ?',
                (int(user_id), anchor or 2**63 - 1, limit + 1, offset),
            ).fetchall()
        has_more = len(rows) > limit
        return [dict(row) for row in rows[:limit]], has_more

    def get_user_request(self, history_id: int, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM usage_history WHERE id=? AND user_id=?",
                (int(history_id), int(user_id)),
            ).fetchone()
        return dict(row) if row is not None else None
