"""Adversarial routing tests for callback and command boundaries."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import bot


def update(uid=7, chat_id=7, chat_type="private", message_id=11, text=""):
    return NS(effective_user=NS(id=uid), effective_chat=NS(id=chat_id, type=chat_type),
              effective_message=NS(message_id=message_id, text=text, reply_text=AsyncMock()))


def context(**data):
    app = NS(bot_data=data)
    return NS(args=[], bot=NS(id=99), application=app)


class RouteBoundaryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_admin = bot.ADMIN_USER_IDS.copy()
        self.old_users = bot.ALLOWED_USER_IDS.copy()
        bot.ADMIN_USER_IDS.clear(); bot.ADMIN_USER_IDS.add(7)
        bot.ALLOWED_USER_IDS.clear(); bot.ALLOWED_USER_IDS.add(7)
        self.ctx = context()

    def tearDown(self):
        bot.ADMIN_USER_IDS.clear(); bot.ADMIN_USER_IDS.update(self.old_admin)
        bot.ALLOWED_USER_IDS.clear(); bot.ALLOWED_USER_IDS.update(self.old_users)

    async def test_untrusted_callback_payloads_never_reach_commands(self):
        attacker = update(uid=404, chat_id=404)
        forbidden = (
            "card:cmd:adduser", "card:cmd:deladmin", "card:cmd:stats",
            "card:cmd:help:admin", "card:list:users:1:extra",
            "card:list:../../admin:1", "card:history:get:9999999999999999999999",
            "card:job:cancel", "card:cmd:unknown",
        )
        with patch.object(bot, "start", new=AsyncMock()) as start, \
             patch.object(bot, "help_command", new=AsyncMock()) as help_cmd, \
             patch.object(bot, "show_allowlist_page", new=AsyncMock()) as allowlist, \
             patch.object(bot, "history_action", new=AsyncMock()) as history, \
             patch.object(bot, "navigation_reply", new=AsyncMock()) as navigate:
            for payload in forbidden:
                await bot.dispatch_card_action(attacker, self.ctx, payload)
            start.assert_not_awaited()
            help_cmd.assert_not_awaited()
            allowlist.assert_not_awaited()
            history.assert_not_awaited()
            navigate.assert_not_awaited()
        self.assertNotIn("pending_admin_commands", self.ctx.application.bot_data)

    async def test_allowed_user_still_cannot_use_admin_review_actions(self):
        self.ctx = context(review_desk=NS(command=AsyncMock()))
        with patch.object(bot, "ADMIN_USER_IDS", set()), patch.object(
            bot, "ALLOWED_USER_IDS", {7}
        ):
            await bot.dispatch_card_action(update(), self.ctx, "card:cmd:approve_all")
        self.ctx.application.bot_data["review_desk"].command.assert_not_awaited()

    async def test_job_callback_cannot_cancel_another_users_job(self):
        job = NS(chat_id=7, owner_id=8, message_id=11,
                 status_message=NS(message_id=11), banner_id="owned",
                 delivery_complete=False, status_sealed=False)
        manager = NS(jobs={"job": job}, cancel=Mock(return_value=[job]))
        self.ctx = context(download_manager=manager)
        with patch.object(bot, "ADMIN_USER_IDS", set()), patch.object(
            bot, "edit_job_status", new=AsyncMock()
        ) as edit:
            await bot.dispatch_card_action(update(uid=7), self.ctx, "card:job:cancel")
        manager.cancel.assert_not_called()
        edit.assert_not_awaited()

    async def test_admin_input_rejects_control_and_command_injection_strings(self):
        self.ctx = context(pending_admin_commands={(7, 7): ("adduser", float("inf"))})
        actor = update(text="12\n/ deladmin 7")
        with patch.object(bot, "reply_html", new=AsyncMock()) as reply:
            self.assertTrue(await bot.handle_admin_input(actor, self.ctx))
        self.assertIn((7, 7), self.ctx.application.bot_data["pending_admin_commands"])
        reply.assert_awaited_once()
        self.assertEqual(self.ctx.args, [])

    async def test_non_admin_cannot_consume_pending_admin_request(self):
        self.ctx = context(pending_admin_commands={(404, 404): ("adduser", float("inf"))})
        with patch.object(bot, "ADMIN_USER_IDS", set()), patch.object(
            bot, "adduser", new=AsyncMock()
        ) as add:
            self.assertFalse(await bot.handle_admin_input(update(uid=404, chat_id=404, text="123"), self.ctx))
            add.assert_not_awaited()
        self.assertEqual(self.ctx.application.bot_data["pending_admin_commands"], {})


if __name__ == "__main__":
    unittest.main()
