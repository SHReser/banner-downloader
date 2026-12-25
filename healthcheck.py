"""Bounded container health probe bound to one polling process instance."""
import json
import math
import os
from pathlib import Path
import stat
import time

MAX_MARKER_BYTES = 4096
MAX_PID = 4_194_304
MAX_FUTURE_SKEW = 5.0
MAX_AGE = 180.0

def _start_ticks(pid: int) -> int | None:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
        fields = raw.rsplit(")", 1)[1].split()
        if len(fields) <= 19 or fields[0] == "Z":
            return None
        return int(fields[19])
    except (OSError, ValueError, IndexError, UnicodeError):
        return None

def main() -> int:
    path = Path(os.environ.get("BANNER_BOT_HEALTH_PATH", "/data/health.json"))
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MARKER_BYTES:
                return 1
            chunks = bytearray()
            while len(chunks) <= MAX_MARKER_BYTES:
                chunk = os.read(fd, min(1024, MAX_MARKER_BYTES + 1 - len(chunks)))
                if not chunk:
                    break
                chunks.extend(chunk)
            raw = bytes(chunks)
        finally:
            os.close(fd)
        if len(raw) > MAX_MARKER_BYTES:
            return 1
        state = json.loads(raw)
        if not isinstance(state, dict):
            return 1
        pid = state.get("pid")
        expected_ticks = state.get("start_ticks")
        poll = state.get("poll")
        if (type(pid) is not int or not 1 <= pid <= MAX_PID
                or type(expected_ticks) is not int or expected_ticks <= 0
                or type(poll) not in (int, float) or not math.isfinite(poll)):
            return 1
        age = time.time() - poll
        if age > MAX_AGE or age < -MAX_FUTURE_SKEW:
            return 1
        actual_ticks = _start_ticks(pid)
        if actual_ticks is None or actual_ticks != expected_ticks:
            return 1
        return 0
    except (OSError, ValueError, TypeError, KeyError, OverflowError,
            UnicodeError, json.JSONDecodeError):
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
