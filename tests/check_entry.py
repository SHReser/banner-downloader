"""Offline application wiring, command and inbound-link boundaries."""
import asyncio
from collections import Counter
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telegram import MessageEntity, Update
from telegram.error import BadRequest
import bot
from task_queue import DownloadManager, DownloadJob, QueueFull


class Entry(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.multiple(bot, ADMIN_USER_IDS={10}, ALLOWED_USER_IDS={7},
                                         ALLOWED_GROUP_IDS={-8}, ALLOWED_CHANNEL_IDS={-9}))
        self.manager = DownloadManager(AsyncMock(), concurrency=1, max_jobs=2)
        self.data = {"download_manager": self.manager}
        self.client = NS(id=20, set_my_commands=AsyncMock(), set_chat_menu_button=AsyncMock())
        self.ctx = NS(bot=self.client, args=[], application=NS(bot=self.client, bot_data=self.data))
        self.msg = NS(text="sample-abcd", caption=None, parse_entities=Mock(return_value={}),
                      parse_caption_entities=Mock(return_value={}), message_id=9, reply_text=AsyncMock())
        self.up = NS(effective_message=self.msg, effective_chat=NS(id=7, type="private"),
                     effective_user=NS(id=7), callback_query=None)
        self.status = NS(message_id=50, chat_id=7, edit_text=AsyncMock())

    def job(self, name="sample-abcd"):
        return DownloadJob(7, name, name, 7, self.status)

    def test_link_precedence_and_id(self):
        link = "https://example.invalid/banner/a-1234"
        for source, expected in ((None, None), ("banner", None), ("http://abc/a-1234", None),
                                 ("正文 a-1234，结束", "a-1234"), ("a-1234 " + link + "?k=1", link)):
            self.assertEqual(bot.extract_link(source), expected)
        entity = MessageEntity(MessageEntity.TEXT_LINK, 0, 2, url=link)
        self.msg.parse_caption_entities.return_value = {entity: "go"}
        self.assertEqual(bot.extract_message_link(self.msg), link)
        self.msg.parse_entities.return_value = {MessageEntity(MessageEntity.URL, 0, 2): "b-4321"}
        self.assertEqual(bot.extract_message_link(self.msg), "b-4321")
        self.msg.parse_entities.return_value = {MessageEntity(MessageEntity.URL, 0, 2): "none"}
        self.assertEqual(bot.extract_message_link(self.msg), link)

    def test_policy_matrix_and_eta(self):
        for who, where, kind, allowed in [(None, -9, "channel", True), (7, 7, "private", True),
                (10, 10, "private", True), (8, 8, "private", False), (7, -6, "group", True),
                (3, -8, "group", True), (3, -6, "group", False), (None, 7, "private", False),
                (None, None, None, False), (7, None, None, True)]:
            up = NS(effective_user=NS(id=who) if who else None,
                    effective_chat=NS(id=where, type=kind) if where else None)
            self.assertIs(bot.is_allowed(up), allowed)
            self.assertIs(bot.is_admin(up), who == 10)
        for n, label in ((-1,"计算中"),(float("inf"),"计算中"),(0,"0 秒"),(70,"1 分 10 秒"),(3600,"1 小时 0 分")):
            self.assertEqual(bot.format_eta(n), label)

    async def test_handle_link_routes(self):
        with patch.object(bot, "enqueue_banner", AsyncMock()) as enqueue, patch.object(bot, "reply_html", AsyncMock()) as say:
            await bot.handle_link(self.up, self.ctx)
            self.assertEqual(enqueue.await_args.args[2:], ("sample-abcd", "sample-abcd"))
            self.msg.text = "#banner_download\nother-1234"
            await bot.handle_link(self.up, self.ctx)
            self.assertEqual(enqueue.await_args.args[2], "other-1234")
            self.msg.text = "no link"
            await bot.handle_link(self.up, self.ctx)
            say.assert_awaited_once()
            self.msg.text = ""
            self.msg.caption = "title-0000"
            await bot.handle_link(self.up, self.ctx)
            self.msg.caption = None
            await bot.handle_link(self.up, self.ctx)
            self.up.effective_message = None
            await bot.handle_link(self.up, self.ctx)
            self.up.effective_user = None
            await bot.handle_link(self.up, self.ctx)
            self.assertEqual(enqueue.await_count, 3)

    async def test_enqueue_rechecks_and_duplicates(self):
        with patch.object(bot, "reply_html", AsyncMock(return_value=self.status)) as reply:
            async def submit(label):
                await bot.enqueue_banner(self.up, self.ctx, label, label, source="history")
            await submit("x")
            self.assertEqual(self.manager.find(7, "x").history_source, "history")
            await submit("x")
            await submit("y")
            await submit("z")
            self.assertEqual(len(self.manager.jobs), 2)
            self.manager.closing = True
            await submit("unavailable")
            self.manager.closing = False
            self.manager.cancel(7, 7)
            with patch.object(self.manager, "submit", side_effect=[QueueFull(), (None, False)]):
                await submit("race1")
                await submit("race2")
            self.assertEqual(self.status.edit_text.await_count, 2)
            def revoke(*args):
                bot.ALLOWED_USER_IDS.clear()
                return self.status
            reply.side_effect = revoke
            await submit("revoked")
            await submit("not-admitted")
            self.assertEqual(self.status.edit_text.await_count, 3)
            self.assertFalse(self.manager.jobs)

    async def test_cancel_command_and_inline(self):
        with patch.object(bot, "reply_html", AsyncMock()) as reply:
            job = self.job()
            self.manager.submit(job)
            self.ctx.args = ["invalid"]
            await bot.cancel_download(self.up, self.ctx)
            self.assertFalse(job.cancel_event.is_set())
            self.ctx.args = [job.banner_id]
            await bot.cancel_download(self.up, self.ctx)
            self.assertTrue(job.cancel_event.is_set())
            self.ctx.args = []
            await bot.cancel_download(self.up, self.ctx)
            self.assertTrue(await bot.enqueue_inline(self.job(), self.ctx))
            self.assertFalse(await bot.enqueue_inline(self.job(), self.ctx))
            self.data.clear()
            self.assertFalse(await bot.enqueue_inline(self.job(), self.ctx))
            await bot.cancel_download(self.up, self.ctx)
            self.up.effective_user = None
            await bot.cancel_download(self.up, self.ctx)
            self.assertEqual(reply.await_count, 4)

    async def test_widget_input_validation_and_dispatch(self):
        raw = {"id": "ok", "data": "card:cmd:help", "chat": {"type": "private", "id": 7},
               "from": {"id": 7, "first_name": "Test", "is_bot": False}, "message_id": 3, "type": {"type": "data"}}
        with patch.object(bot.cards, "answer_widget", AsyncMock()) as ack, \
             patch.object(bot, "dispatch_card_action", AsyncMock()) as dispatch, \
             patch.object(bot, "approval_callback", AsyncMock()) as approve:
            for key, value in (("id", 1),("id", ""),("data",None),("data","界"*25),("chat",None),
                               ("from",[]),("chat",{"type":"group"}),("from",{"id":0}),("from",{"id":10}),
                               ("from",{"id":True}),("message_id",-2),("message_id",None),
                               ("type",{}),("type",None),("data","unknown")):
                await bot.widget_update(NS(api_kwargs={"widget_query": {**raw, key:value}}), self.ctx)
            dispatch.assert_not_awaited()
            await bot.widget_update(NS(api_kwargs={}), self.ctx)
            self.data["identity_directory"] = Mock()
            await bot.widget_update(Update.de_json({"update_id":1,"widget_query":raw}, self.client), self.ctx)
            dispatch.assert_awaited_once()
            await bot.widget_update(NS(api_kwargs={"widget_query": dict(raw, data="access:test")}), self.ctx)
            approve.assert_awaited_once()
            self.assertEqual(ack.await_count, 16)

    async def test_health_and_routes(self):
        client = bot.HealthExtBot("123456:ABCDEF")
        with patch.object(bot.ExtBot, "get_updates", AsyncMock(return_value=[])), \
             patch.object(bot.logger, "info") as info:
            await client.get_updates()
            await client.get_updates()
            info.assert_called_once_with("BANNER_POLL_OK")
        metrics = NS(api=Counter())
        object.__setattr__(client, "_runtime_metrics", metrics)
        with patch.object(bot.ExtBot, "_do_post", AsyncMock(side_effect=[1, RuntimeError()])):
            self.assertEqual(await client._do_post("sample", {}), 1)
            with self.assertRaises(RuntimeError):
                await client._do_post("sample", {})
            self.assertEqual(metrics.api, {"calls": 2, "errors": 1})
        with patch.object(bot.Application, "builder") as builder, patch.object(bot, "HealthExtBot"):
            app = builder.return_value.bot.return_value.post_init.return_value.post_stop.return_value.build.return_value
            bot.main()
            self.assertGreater(app.add_handler.call_count, 25)
            self.assertIn("widget_query", app.run_polling.call_args.kwargs["allowed_updates"])

    async def test_lifecycle_in_disposable_directory(self):
        app = self.ctx.application
        self.client.set_my_commands.side_effect = [True, True, True, BadRequest("chat unavailable")]
        await bot.initialize_jobs(app)
        try:
            self.assertEqual(len(self.data["download_manager"].workers), 3)
            self.assertIn("review_desk", self.data)
            self.assertIsNone(self.data["inline_storage_chat_id"])
            self.client.set_chat_menu_button.assert_awaited_once()
        finally:
            await bot.shutdown_jobs(app)
        self.assertFalse(self.data["download_manager"].workers)
        await bot.shutdown_jobs(NS(bot_data={}))

    async def test_navigation_and_help(self):
        with patch.object(bot.cards, "send", AsyncMock()) as send, patch.object(bot.cards, "edit", AsyncMock()) as edit:
            await bot.bot_version(self.up, self.ctx)
            self.msg.reply_text.assert_awaited_once()
            self.up.callback_query = NS()
            await bot.help_command(self.up, self.ctx)
            edit.assert_awaited_once()
            self.msg.is_widget = True
            await bot.help_command(self.up, self.ctx)
            send.assert_awaited_once()
            self.msg.is_widget = False
            edit.side_effect = [BadRequest("message is not modified"), BadRequest("bad text")]
            await bot.navigation_reply(self.up, self.ctx, "x")
            with self.assertRaises(BadRequest):
                await bot.navigation_reply(self.up, self.ctx, "x")
            self.up.effective_user = NS(id=8)
            self.data["access_requests"] = NS(request=AsyncMock())
            await bot.start(self.up, self.ctx)
            self.data["access_requests"].request.assert_awaited_once()
            self.up.effective_message = None
            await bot.help_command(self.up, self.ctx)
