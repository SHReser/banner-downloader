import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import bot


class BotFinalTests(unittest.IsolatedAsyncioTestCase):
    def update(self, user_id=7):
        return SimpleNamespace(effective_user=SimpleNamespace(id=user_id),
                               effective_chat=SimpleNamespace(id=user_id, type="private"),
                               effective_message=SimpleNamespace())

    async def test_invalid_user_and_admin_ids_are_rejected(self):
        with patch.object(bot, "ADMIN_USER_IDS", {7}), patch.object(bot, "ALLOWED_USER_IDS", set()), \
             patch.object(bot, "_persist_lists") as persist, \
             patch.object(bot, "reply_html", new=AsyncMock()) as reply:
            ctx = SimpleNamespace(args=["0"])
            await bot.adduser(self.update(), ctx)
            await bot.addadmin(self.update(), SimpleNamespace(args=["-2"]))
        persist.assert_not_called()
        self.assertEqual(reply.await_count, 2)

    def test_directory_fsync_failure_keeps_config_and_callers_consistent(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            old = bot.CONFIG_PATH
            bot.CONFIG_PATH = path
            try:
                with patch.object(bot.os, "fsync", side_effect=[None, OSError("directory" )]):
                    bot.save_config({"allowed_user_ids": [11]})
                self.assertEqual(json.loads(path.read_text())["allowed_user_ids"], [11])
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            finally:
                bot.CONFIG_PATH = old

if __name__ == "__main__":
    unittest.main()
