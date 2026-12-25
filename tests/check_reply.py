"""Round-trip the inline article through real PTB update objects offline."""
import copy
from datetime import datetime, timezone
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from telegram import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message, Update, User
import bot
import inline_protocol as ip


class ReplyProtocol(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.multiple(bot, ALLOWED_USER_IDS={7}, ADMIN_USER_IDS=set()))
        self.user = User(7, "Owner", False)
        self.via = User(10, "Bot", True)
        self.ctx = NS(bot=NS(id=10), application=NS(bot_data={}))
        q = NS(from_user=self.user, query="example-abcd", answer=AsyncMock())
        await bot.inline_query(NS(inline_query=q), self.ctx)
        self.article = q.answer.await_args.args[0][0]
        self.rich = self.article.input_message_content.api_kwargs["rich_message"]
        self.deps = bot.inline_dependencies()
        del self.deps["label"]

    def message(self, **options):
        fields = dict(message_id=42, chat=Chat(-50, "supergroup"), date=datetime.now(timezone.utc),
                      via_bot=self.via, from_user=self.user, api_kwargs={"rich_message":self.rich})
        msg = Message(**{**fields, **options})
        msg.set_bot(self.ctx.bot)
        return msg

    def claim(self, **fields):
        return ip.claim_reply_message(self.message(**fields), self.ctx, **self.deps)

    async def test_actual_article_claims_once(self):
        msg = self.message(message_thread_id=3)
        update = Update(1, message=msg)
        self.assertTrue(ip.RICH_SOURCE.check_update(update))
        self.assertTrue(bot.link_message_filter().check_update(update))
        self.assertFalse(ip.RICH_SOURCE.check_update(Update(1, edited_message=msg)))
        with patch.object(bot, "enqueue_banner", AsyncMock()) as enqueue:
            await bot.handle_link(update, self.ctx)
            await bot.handle_link(update, self.ctx)
            await bot.handle_link(Update(2, edited_message=msg), self.ctx)
            enqueue.assert_awaited_once()
            self.assertEqual(enqueue.await_args.args[2], "example-abcd")
            self.assertEqual(enqueue.await_args.kwargs["source"], "inline")

    async def test_text_compatibility(self):
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("go", callback_data=ip.REPLY + self.article.id)]])
        fields = dict(api_kwargs={}, reply_markup=markup)
        self.assertIsNone(self.claim(**fields, text="bad-abcd"))
        self.assertIsNone(self.claim(api_kwargs={}, text="example-abcd"))
        self.assertEqual(self.claim(**fields, text="example-abcd").owner, 7)

    async def test_message_identity_boundaries(self):
        for fields in (dict(via_bot=None),dict(via_bot=self.user),dict(via_bot=User(11, "Other", True)),
                dict(from_user=None),dict(message_id=0),dict(chat=Chat(0, "group")),
                dict(chat=Chat(8, "private")),dict(chat=Chat(3,"group")),dict(chat=Chat(-9,"channel")),
                dict(message_thread_id=-1),dict(is_automatic_forward=True),dict(sender_chat=Chat(-1,"group")),
                dict(caption="caption"),dict(text="other"),dict(api_kwargs={}),
                dict(reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("extra", callback_data="1")]]))):
            with self.subTest(fields=fields):
                self.assertIsNone(self.claim(**fields))
        self.assertEqual(self.claim(chat=Chat(7, "private")).owner, 7)

    async def test_shape_and_field_boundaries(self):
        for key, value in (("is_rtl", 1), ("skip_entity_detection",False),("blocks", None), ("blocks",[]), ("extra",1)):
            self.assertIsNone(self.claim(api_kwargs={"rich_message":{**self.rich,key:value}}))
        for slot, attr, invalid in ((0,"size",[True,4]),(0,"text",[None,"", "x"*181]),(0,"type",["text"]),
                  (1,"type",["other"]),(1,"text",[1,"","x"*2049,"https://example.invalid/banner/diff-abcd"]),
                  (2,"type",["none"]),(2,"buttons",[1,[]]),(2,"align",["wrong"]),
                  (3,"text",["wrong"]),(3,"callback_data",[None,"short","x"*(len(ip.REPLY)+24),ip.REPLY+"."*24]),
                  (4,"url",[None,"","x"*2049,"https://example.invalid"]),(4,"style",["bad"]),(4,"text",["?"])):
            for value in invalid:
                rich = copy.deepcopy(self.rich)
                entries = [*rich["blocks"], *rich["blocks"][2]["buttons"]]
                entries[slot][attr] = value
                with self.subTest(slot=slot, attr=attr, value=str(value)[:25]):
                    self.assertIsNone(self.claim(api_kwargs={"rich_message":rich}))
        self.assertIsNotNone(self.claim())

    async def test_store_rotates_source_and_token_after_expiry(self):
        clock = [4]
        store = ip._Store(ttl=2, clock=lambda:clock[0])
        with patch.object(ip.secrets, "token_urlsafe", return_value="a"*24):
            tok = store.issue(7, "x")
            self.assertTrue(store.claim_reply(tok, -9, 12))
            self.assertIsNone(store.issue(7, "x"))
            self.assertTrue(store.claim("mid"))
            clock[0] = 6
            self.assertIsNone(store.lookup(tok,7))
            self.assertFalse(store.reply_sources)
            self.assertFalse(store.claims)
            self.assertIsNotNone(store.issue(7, "x"))
