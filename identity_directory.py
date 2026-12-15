"""Small private cache of identity metadata for IDs in configured allowlists.

Telegram cannot globally resolve arbitrary numeric IDs. This directory keeps
objects observed in bot updates and refreshes cache misses with getChat. It
never stores chat invite links or data for unrelated group participants.
"""

import asyncio
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time


_USERNAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{4,31}\Z")
_ID = re.compile(r"-?[0-9]+\Z")
_USER_TYPES = {"user"}
_CHAT_TYPES = {"group", "supergroup", "channel"}


def _clean_username(value):
    """Return a Telegram username only when it has a legal bare form."""
    if not isinstance(value, str) or not _USERNAME.fullmatch(value):
        return ""
    return value


def _valid_timestamp(value):
    latest = time.time() + 86400
    if type(value) is int:
        return 0 <= value <= latest
    return type(value) is float and math.isfinite(value) and 0 <= value <= latest


def _numeric_id(value, *, user=False):
    if type(value) is int:
        ident = value
    elif isinstance(value, str) and _ID.fullmatch(value):
        try:
            ident = int(value)
        except (ValueError, OverflowError):
            return None
    else:
        return None
    if ident == 0 or (user and ident < 0):
        return None
    return ident


class IdentityDirectory:
    VERSION = 1
    REFRESH_SECONDS = 86400

    def __init__(self, path):
        self.path = Path(path)
        self.users = {}
        self.chats = {}
        self.lookup_attempts = {}
        self._load()

    def _load(self):
        """Load valid rows from an optional cache; all cache failures are benign."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict) or type(data.get("version")) is not int \
                or data.get("version") != self.VERSION:
            return

        loaded_users, loaded_chats, loaded_attempts = {}, {}, {}
        for field, target, expected_types, user_ids in (
                ("users", loaded_users, _USER_TYPES, True),
                ("chats", loaded_chats, _CHAT_TYPES, False)):
            rows = data.get(field, {})
            if not isinstance(rows, dict):
                continue
            for key, row in rows.items():
                if not isinstance(key, str) or not key.lstrip("-").isdigit():
                    continue
                ident = _numeric_id(key, user=user_ids)
                if ident is None or str(ident) != key or not isinstance(row, dict):
                    continue
                name = row.get("name", "")
                username = row.get("username", "")
                record_type = row.get("type", "")
                updated_at = row.get("updated_at", 0)
                if (not isinstance(name, str) or not isinstance(username, str)
                        or not isinstance(record_type, str)
                        or record_type not in expected_types
                        or not _valid_timestamp(updated_at)):
                    continue
                target[key] = {
                    "name": " ".join(name.split())[:200],
                    "username": _clean_username(username),
                    "type": record_type,
                    "updated_at": updated_at,
                }

        attempts = data.get("lookup_attempts", {})
        if isinstance(attempts, dict):
            for key, value in attempts.items():
                ident = _numeric_id(key)
                if (ident is not None and str(ident) == key and _valid_timestamp(value)):
                    loaded_attempts[key] = value

        self.users = loaded_users
        self.chats = loaded_chats
        self.lookup_attempts = loaded_attempts

    def _save(self):
        """Best-effort atomic write. The cache must never block bot operation."""
        fd = None
        name = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix="." + self.path.name + ".",
                                        dir=self.path.parent)
            output_fd, fd = fd, None
            with os.fdopen(output_fd, "w", encoding="utf-8") as output:
                if hasattr(os, "fchmod"):
                    os.fchmod(output.fileno(), 0o600)
                json.dump({"version": self.VERSION, "users": self.users,
                           "chats": self.chats,
                           "lookup_attempts": self.lookup_attempts},
                          output, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(name, self.path)
            name = None
            return True
        except (OSError, TypeError, ValueError, OverflowError):
            return False
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if name is not None:
                try:
                    os.unlink(name)
                except OSError:
                    pass

    @staticmethod
    def _user_record(user):
        user_id = getattr(user, "id", None)
        if type(user_id) is not int or user_id <= 0:
            return None
        first = getattr(user, "first_name", None)
        last = getattr(user, "last_name", None)
        parts = [part.strip() for part in (first, last)
                 if isinstance(part, str) and part.strip()]
        full_name = " ".join(parts)
        username = _clean_username(getattr(user, "username", None))
        return str(user_id), {"name": full_name[:200], "username": username,
                              "type": "user", "updated_at": time.time()}

    @staticmethod
    def _chat_record(chat):
        chat_id = getattr(chat, "id", None)
        chat_type = getattr(chat, "type", None)
        if type(chat_id) is not int or chat_id == 0 or chat_type not in _CHAT_TYPES:
            return None
        title = getattr(chat, "title", None)
        name = title.strip() if isinstance(title, str) else ""
        username = _clean_username(getattr(chat, "username", None))
        return str(chat_id), {"name": name[:200], "username": username,
                              "type": chat_type, "updated_at": time.time()}

    def _put(self, target, record):
        if not record:
            return False
        key, value = record
        old = target.get(key)
        if old:
            old_name = old.get("name", "")
            new_name = value.get("name", "")
            # Metadata updates may omit a name. Keep the previously known full name.
            if (isinstance(old_name, str) and old_name
                    and (not new_name or (value.get("type") == "user"
                         and old_name.startswith(new_name + " ")))):
                value["name"] = old_name
            if all(old.get(field) == value[field]
                   for field in ("name", "username", "type")):
                old["updated_at"] = value["updated_at"]
                return False
        target[key] = value
        return True

    def remember_user(self, user):
        return self._put(self.users, self._user_record(user))

    def remember_chat(self, chat):
        if getattr(chat, "type", None) == "private":
            # getChat for a private user has first_name / last_name and optional username.
            return self._put(self.users, self._user_record(chat))
        return self._put(self.chats, self._chat_record(chat))

    def save(self):
        return self._save()

    def remember_update(self, update, user_ids, chat_ids):
        changed = False
        user = getattr(update, "effective_user", None)
        chat = getattr(update, "effective_chat", None)
        if user is not None and getattr(user, "id", None) in user_ids:
            changed = self.remember_user(user) or changed
        if chat is not None and getattr(chat, "id", None) in chat_ids:
            changed = self.remember_chat(chat) or changed
        if changed:
            self._save()

    @staticmethod
    def _expected_chat_types(label, kind):
        if kind == "channel":
            return {"channel"}
        if kind == "group":
            return {"group", "supergroup"}
        if kind != "chat":
            return set()
        normalized = str(label).strip().lower()
        if "channel" in normalized or "频道" in normalized:
            return {"channel"}
        if "group" in normalized or "群" in normalized:
            return {"group", "supergroup"}
        return _CHAT_TYPES

    async def resolve_many(self, bot, groups):
        """Refresh configured identities, with at most five getChat calls at once."""
        now = time.time()
        pending = {}
        for label, ids, kind in groups:
            if kind not in {"user", "chat", "group", "channel"}:
                continue
            is_user = kind == "user"
            target = self.users if is_user else self.chats
            for raw_id in ids:
                ident = _numeric_id(raw_id, user=is_user)
                if ident is None:
                    continue
                key = str(ident)
                row = target.get(key)
                attempted = self.lookup_attempts.get(key, 0)
                if ((row is None or now - row.get("updated_at", 0) >= self.REFRESH_SECONDS)
                        and now - attempted >= self.REFRESH_SECONDS):
                    pending[(key, kind)] = (ident, label)
        if not pending:
            return

        semaphore = asyncio.Semaphore(5)

        async def lookup(item):
            (key, kind), (chat_id, label) = item
            async with semaphore:
                self.lookup_attempts[key] = time.time()
                try:
                    result = await bot.get_chat(chat_id)
                except Exception:
                    return False
                if type(getattr(result, "id", None)) is not int or result.id != chat_id:
                    return False
                result_type = getattr(result, "type", None)
                if kind == "user":
                    if result_type != "private":
                        return False
                    record = self._user_record(result)
                    target = self.users
                else:
                    expected = self._expected_chat_types(label, kind)
                    if result_type not in expected:
                        return False
                    record = self._chat_record(result)
                    target = self.chats
                if not record or record[0] != key:
                    return False
                return self._put(target, record)

        await asyncio.gather(*(lookup(item) for item in pending.items()))
        self._save()

    def entries(self, ids, kind):
        source = self.users if kind == "user" else self.chats
        output = []
        normalized_ids = {_numeric_id(value, user=kind == "user") for value in ids}
        for ident in sorted(value for value in normalized_ids if value is not None):
            record = source.get(str(ident), {})
            name = " ".join((record.get("name", "") or "").split())
            username = _clean_username(record.get("username", ""))
            if name and username:
                label = f"{name} · @{username} · {ident}"
            elif name:
                label = f"{name} · {ident}"
            elif username:
                label = f"@{username} · {ident}"
            else:
                label = str(ident)
            if kind == "user":
                url = f"tg://user?id={ident}"
            elif username and record.get("type") in {"supergroup", "channel"}:
                url = "https://t.me/" + username
            else:
                # Private/basic groups have no public URL derivable from their ID.
                url = None
            output.append({"id": ident, "label": label, "url": url})
        return output
