"""Container health probe based on the bot polling heartbeat."""
import json
import os
from pathlib import Path
import signal
import time

def main() -> int:
    path = Path(os.environ.get("BANNER_BOT_HEALTH_PATH", "/data/health.json"))
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        pid = state["pid"]
        poll = float(state["poll"])
        if type(pid) is not int or pid <= 0 or time.time() - poll > 180:
            return 1
        os.kill(pid, signal.SIGCONT)
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
