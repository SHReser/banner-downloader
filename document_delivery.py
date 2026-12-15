"""Best-effort cleanup for transient Telegram progress messages."""
import asyncio

from telegram.error import BadRequest, NetworkError, RetryAfter


def _reason(exc):
    reason = str(exc).casefold().strip().replace('’', "'").replace('_', ' ')
    return reason.removeprefix('bad request: ').rstrip('.')


async def delete_message(message):
    """Return True only for an acknowledged removal or an already-absent message."""
    for attempt in range(2):
        try:
            return await message.delete() is True
        except BadRequest as exc:
            return _reason(exc) == 'message to delete not found'
        except RetryAfter as exc:
            delay = exc.retry_after
            delay = delay.total_seconds() if hasattr(delay, 'total_seconds') else delay
            if attempt or not isinstance(delay, (int, float)) or not 0 <= delay <= 3:
                return False
            await asyncio.sleep(delay)
        except (NetworkError, TimeoutError):
            if attempt:
                return False
        except Exception:
            return False
    return False
