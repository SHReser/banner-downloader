"""Offline branch coverage for bot command/card/admin dispatch."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import bot


def update(uid=7, chat_id=7, chat_type="private", message_id=11, text=""):
    user = NS(id=uid)
    chat = NS(id=chat_id, type=chat_type)
    message = NS(message_id=message_id, text=text)
    return NS(effective_user=user, effective_chat=chat, effective_message=message)


def context(**data):
    return NS(args=[], bot_data=data, bot=Mock(), application=NS(bot_data=data))


class CommandDispatchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_admin = bot.ADMIN_USER_IDS.copy()
        self.old_users = bot.ALLOWED_USER_IDS.copy()
        bot.ADMIN_USER_IDS.clear()
        bot.ADMIN_USER_IDS.add(7)
        bot.ALLOWED_USER_IDS.clear()
        self.ctx = context()

    def tearDown(self):
        bot.ADMIN_USER_IDS.clear(); bot.ADMIN_USER_IDS.update(self.old_admin)
        bot.ALLOWED_USER_IDS.clear(); bot.ALLOWED_USER_IDS.update(self.old_users)

    async def test_missing_actor_and_unknown_payload_are_noops(self):
        missing = NS(effective_user=None, effective_chat=None)
        await bot.dispatch_card_action(missing, self.ctx, "card:cmd:start")
        with patch.object(bot, "start", new=AsyncMock()) as start:
            await bot.dispatch_card_action(update(uid=99), self.ctx, "card:cmd:unknown")
            start.assert_not_awaited()

    async def test_unauthorized_start_help_are_the_only_allowed_commands(self):
        self.ctx = context()
        with patch.object(bot, "start", new=AsyncMock()) as start, patch.object(
            bot, "help_command", new=AsyncMock()
        ) as help_command:
            await bot.dispatch_card_action(update(uid=99), self.ctx, "card:cmd:start")
            await bot.dispatch_card_action(update(uid=99), self.ctx, "card:cmd:help")
            await bot.dispatch_card_action(update(uid=99), self.ctx, "card:cmd:admin")
        start.assert_awaited_once(); help_command.assert_awaited_once()

    async def test_command_routes_clear_pending_and_reset_args(self):
        self.ctx = context(pending_admin_commands={(7, 7): ("adduser", 99)})
        with patch.object(bot, "list_lists", new=AsyncMock()) as handler:
            self.ctx.args = ["stale"]
            await bot.dispatch_card_action(update(), self.ctx, "card:cmd:list")
        handler.assert_awaited_once_with(update(), self.ctx)
        self.assertEqual(self.ctx.args, [])
        self.assertNotIn((7, 7), self.ctx.bot_data["pending_admin_commands"])

    async def test_modify_button_requires_admin_and_stores_five_minute_request(self):
        with patch.object(bot.time, "monotonic", return_value=10):
            await bot.dispatch_card_action(update(uid=99), self.ctx, "card:cmd:adduser")
        self.assertNotIn((7, 7), self.ctx.bot_data.get("pending_admin_commands", {}))
        with patch.object(bot.time, "monotonic", return_value=10), patch.object(
            bot, "navigation_reply", new=AsyncMock()
        ) as reply:
            await bot.dispatch_card_action(update(), self.ctx, "card:cmd:adduser")
        self.assertEqual(self.ctx.bot_data["pending_admin_commands"][(7, 7)], ("adduser", 310))
        reply.assert_awaited_once()

    async def test_admin_page_and_list_reject_group_but_render_private(self):
        with patch.object(bot, "navigation_reply", new=AsyncMock()) as reply:
            await bot.admin(update(chat_type="group"), self.ctx)
            self.assertEqual(reply.await_count, 1)
            reply.reset_mock()
            await bot.admin(update(), self.ctx)
        self.assertEqual(reply.await_count, 1)
        with patch.object(bot, "navigation_reply", new=AsyncMock()) as reply:
            await bot.list_lists(update(chat_type="group"), self.ctx)
            reply.assert_awaited_once()

    async def test_allowlist_page_invalid_and_out_of_range_do_not_touch_directory(self):
        directory = NS(resolve_many=AsyncMock(), entries=Mock(return_value=[]))
        self.ctx = context(identity_directory=directory)
        with patch.object(bot, "navigation_reply", new=AsyncMock()) as reply:
            for kind, page in (("bogus", "0"), ("users", "nope"), ("users", "2")):
                with self.subTest(kind=kind, page=page):
                    await bot.show_allowlist_page(update(), self.ctx, kind, page)
        directory.resolve_many.assert_not_awaited(); reply.assert_not_awaited()

    async def test_allowlist_pages_are_sorted_and_three_items_per_page(self):
        bot.ALLOWED_USER_IDS.update({9, 2, 7, 4})
        directory = NS(resolve_many=AsyncMock(), entries=Mock(return_value=[]))
        self.ctx = context(identity_directory=directory)
        with patch.object(bot, "navigation_reply", new=AsyncMock()) as reply:
            await bot.show_allowlist_page(update(), self.ctx, "users", "1")
        args = directory.resolve_many.await_args.args[1]
        self.assertEqual(args[0][1], [9])
        directory.entries.assert_called_once_with([9], "user")
        reply.assert_awaited_once()


class AdminInputTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.old_admin = bot.ADMIN_USER_IDS.copy(); bot.ADMIN_USER_IDS.clear(); bot.ADMIN_USER_IDS.add(7)
        self.pending = {(7, 7): ("adduser", 200)}
        self.ctx = context(pending_admin_commands=self.pending)

    def tearDown(self):
        bot.ADMIN_USER_IDS.clear(); bot.ADMIN_USER_IDS.update(self.old_admin)

    async def test_expired_or_non_admin_pending_input_is_removed(self):
        with patch.object(bot.time, "monotonic", return_value=201):
            self.assertFalse(await bot.handle_admin_input(update(), self.ctx))
        self.assertEqual(self.pending, {})
        self.pending[(7, 99)] = ("adduser", 999)
        self.assertFalse(await bot.handle_admin_input(update(uid=99, chat_id=7), self.ctx))

    async def test_invalid_id_keeps_pending_entry_and_replies(self):
        self.ctx = context(pending_admin_commands={(7, 7): ("adduser", float("inf"))})
        with patch.object(bot, "reply_html", new=AsyncMock()) as reply:
            self.assertTrue(await bot.handle_admin_input(update(text="12x"), self.ctx))
        self.assertIn((7, 7), self.ctx.bot_data["pending_admin_commands"])
        reply.assert_awaited_once()

    async def test_valid_id_dispatches_selected_function_and_consumes_pending(self):
        self.ctx = context(pending_admin_commands={(7, 7): ("adduser", float("inf"))})
        with patch.object(bot, "adduser", new=AsyncMock()) as add:
            self.assertTrue(await bot.handle_admin_input(update(text="-42"), self.ctx))
        self.assertNotIn((7, 7), self.ctx.bot_data["pending_admin_commands"])
        self.assertEqual(self.ctx.args, ["-42"])
        add.assert_awaited_once_with(update(text="-42"), self.ctx)


if __name__ == "__main__":
    unittest.main()
