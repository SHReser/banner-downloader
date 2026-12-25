"""Offline edge tests for bot history interactions."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import bot


def make_update(uid=41, chat_type="private", chat_id=None, message=True):
    user = NS(id=uid)
    chat = NS(id=uid if chat_id is None else chat_id, type=chat_type)
    return NS(effective_user=user, effective_chat=chat,
              effective_message=NS(text="/history") if message else None)


class HistoryGateTests(unittest.TestCase):
    def test_private_gate_component_boundaries(self):
        valid = make_update()
        with patch.object(bot, "is_allowed", return_value=True):
            self.assertEqual(bot._private_history_user(valid), 41)
            cases = [make_update(chat_type="group"), make_update(chat_id=9),
                     make_update(message=False),
                     NS(effective_user=None, effective_chat=valid.effective_chat,
                        effective_message=valid.effective_message),
                     NS(effective_user=valid.effective_user, effective_chat=None,
                        effective_message=valid.effective_message)]
            for item in cases:
                with self.subTest(item=item):
                    self.assertIsNone(bot._private_history_user(item))
        with patch.object(bot, "is_allowed", return_value=False):
            self.assertIsNone(bot._private_history_user(valid))


class HistoryCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.upd = make_update()
        self.history = NS(list_user=Mock())
        self.context = NS(application=NS(bot_data={
            "download_manager": NS(history=self.history),
            "pending_admin_commands": {(41, 41): "pending"}}))

    async def test_denied_does_not_clear_pending_or_read_database(self):
        with patch.object(bot, "_private_history_user", return_value=None):
            await bot.history_command(self.upd, self.context)
        self.history.list_user.assert_not_called()
        self.assertIn((41, 41), self.context.application.bot_data["pending_admin_commands"])

    async def test_database_failure_and_invalid_later_page_report_notice(self):
        reply = AsyncMock()
        for result, page in ((None, 0), (([], False), 2)):
            with self.subTest(result=result), \
                 patch.object(bot, "_private_history_user", return_value=41), \
                 patch.object(bot, "db_call", new=AsyncMock(return_value=result)), \
                 patch.object(bot, "reply_html", reply):
                await bot.history_command(self.upd, self.context, page=page, anchor=18)
            self.assertEqual(reply.await_count, 1)
            reply.reset_mock()

    async def test_identity_change_after_db_and_existing_anchor(self):
        navigation = AsyncMock()
        records = ([{"id": 15, "banner_id":"Banner-42", "title":"T", "requested_at":1, "status":"completed", "cache_hit":False, "missing_images":0}], True)
        with patch.object(bot, "_private_history_user", side_effect=[41, None]), \
             patch.object(bot, "db_call", new=AsyncMock(return_value=records)), \
             patch.object(bot, "navigation_reply", navigation):
            await bot.history_command(self.upd, self.context)
        navigation.assert_not_awaited()
        with patch.object(bot, "_private_history_user", return_value=41), \
             patch.object(bot, "db_call", new=AsyncMock(return_value=records)), \
             patch.object(bot, "navigation_reply", navigation):
            await bot.history_command(self.upd, self.context, page=1, anchor=8)
        self.assertEqual(navigation.await_args.args[2],
                         bot.ui.history_page(records[0], page=1, anchor=8, has_more=True))


class HistoryButtonTests(unittest.IsolatedAsyncioTestCase):
    def message(self, owner=9, *, forward=None, via=None, keyboard=None, rich=None):
        msg = Mock(spec=bot.Message)
        msg.from_user = NS(id=owner)
        msg.forward_origin, msg.via_bot = forward, via
        msg.reply_markup = NS(inline_keyboard=keyboard or [])
        msg.api_kwargs = {}
        msg.to_dict.return_value = {"rich_message": rich}
        return msg

    def test_authorship_forward_and_callback_data_sources(self):
        key = "card:history:get:8"
        for msg in (object(), self.message(owner=10),
                    self.message(forward=object()), self.message(via=object())):
            self.assertFalse(bot._history_button(msg, 9, key))
        self.assertTrue(bot._history_button(
            self.message(keyboard=[[NS(callback_data=key)]]), 9, key))
        rich = {"blocks": [{"type": "buttons", "buttons": [{"callback_data": key}]}]}
        self.assertTrue(bot._history_button(self.message(rich=rich), 9, key))
        self.assertFalse(bot._history_button(self.message(rich={"blocks": [None]}), 9, key))

    async def test_bad_overflow_and_untrusted_button_callbacks_are_ignored(self):
        msg = self.message(keyboard=[[NS(callback_data="other")]])
        upd = make_update(); upd.effective_message = msg
        history = NS(get_user_request=Mock())
        context = NS(bot=NS(id=9), application=NS(bot_data={
            "download_manager": NS(history=history)}))
        with patch.object(bot, "_private_history_user", return_value=41):
            for data in ("wrong", "card:history:get:0", "card:history:get:9223372036854775808"):
                await bot.history_action(upd, context, data)
        history.get_user_request.assert_not_called()

    async def test_queued_missing_and_failed_records_have_distinct_results(self):
        data = "card:history:get:8"
        msg = self.message(keyboard=[[NS(callback_data=data)]])
        upd = make_update(); upd.effective_message = msg
        history = NS(get_user_request=Mock())
        context = NS(bot=NS(id=9), application=NS(bot_data={
            "download_manager": NS(history=history)}))
        notice, enqueue = AsyncMock(), AsyncMock()
        for record in (None, {"status": "queued", "banner_id": "x"}):
            with self.subTest(record=record), \
                 patch.object(bot, "_private_history_user", return_value=41), \
                 patch.object(bot, "db_call", new=AsyncMock(return_value=record)), \
                 patch.object(bot, "reply_html", notice):
                await bot.history_action(upd, context, data)
            self.assertEqual(notice.await_count, 1)
            notice.reset_mock()
        with patch.object(bot, "_private_history_user", return_value=41), \
             patch.object(bot, "db_call", new=AsyncMock(return_value={"status": "failed", "banner_id": "x"})), \
             patch.object(bot, "enqueue_banner", enqueue), \
             patch.object(bot.ui, "banner_url", return_value="url"):
            await bot.history_action(upd, context, data)
        enqueue.assert_awaited_once_with(upd, context, "x", "url", source="history")

    async def test_identity_change_while_loading_record_stops_requeue(self):
        data = "card:history:get:8"
        msg = self.message(keyboard=[[NS(callback_data=data)]])
        upd = make_update(); upd.effective_message = msg
        context = NS(bot=NS(id=9), application=NS(bot_data={
            "download_manager": NS(history=NS(get_user_request=Mock()))}))
        enqueue = AsyncMock()
        with patch.object(bot, "_private_history_user", side_effect=[41, None]), \
             patch.object(bot, "db_call", new=AsyncMock(return_value={"status": "completed", "banner_id": "x"})), \
             patch.object(bot, "enqueue_banner", enqueue):
            await bot.history_action(upd, context, data)
        enqueue.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
