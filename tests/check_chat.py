"""Offline branch checks for chat applications and identity metadata."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from telegram.error import BadRequest, TelegramError

from chat_applications import ChatApplications, VerificationError, private_user
from identity_directory import IdentityDirectory


class VerifyTests(unittest.IsolatedAsyncioTestCase):
    async def test_verify_accepts_group_admin_and_returns_fallback_title(self):
        bot = NS(id=500, get_chat=AsyncMock(return_value=NS(
            id=-100, type="supergroup", title=None)),
            get_chat_member=AsyncMock(side_effect=[NS(status="administrator", can_manage_chat=True),
                                                   NS(status="creator")]))
        with tempfile.TemporaryDirectory() as td:
            apps = ChatApplications(Path(td) / "apps.json", set(), set(), set(), Mock())
            self.assertEqual(await apps.verify(bot, "group", -100, 7), "-100")
        self.assertEqual(bot.get_chat_member.await_count, 2)

    async def test_verify_rejects_wrong_type_missing_bot_rights_and_nonadmin(self):
        cases = [
            (NS(id=-1, type="channel", title="x"), [NS(status="administrator", can_manage_chat=True)], "group"),
            (NS(id=-1, type="group", title="x"), [NS(status="member")], "group"),
            (NS(id=-1, type="channel", title="x"), [NS(status="administrator", can_post_messages=False)], "channel"),
            (NS(id=-1, type="group", title="x"), [NS(status="administrator", can_manage_chat=True), NS(status="member")], "group"),
        ]
        for chat, members, kind in cases:
            bot = NS(id=500, get_chat=AsyncMock(return_value=chat),
                     get_chat_member=AsyncMock(side_effect=members))
            with tempfile.TemporaryDirectory() as td:
                apps = ChatApplications(Path(td) / "apps.json", set(), set(), set(), Mock())
                with self.assertRaises(VerificationError):
                    await apps.verify(bot, kind, -1, 7)

    def test_private_user_requires_self_chat_and_nonbot(self):
        self.assertEqual(private_user(NS(effective_chat=NS(type="private", id=4),
                                         effective_user=NS(id=4, is_bot=False))), 4)
        for chat, user in [(NS(type="group", id=4), NS(id=4, is_bot=False)),
                           (NS(type="private", id=5), NS(id=4, is_bot=False)),
                           (NS(type="private", id=4), NS(id=4, is_bot=True))]:
            self.assertIsNone(private_user(NS(effective_chat=chat, effective_user=user)))


class SubmitAndDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def make_apps(self, td):
        apps = ChatApplications(Path(td) / "apps.json", {1, 2}, set(), set(), Mock())
        apps.sessions[9] = dict(kind="group", rid=123, expires=9999999999, cid=-50, title="Group",
                                confirmation_message_id=88)
        return apps

    async def test_submit_creates_pending_row_and_validates_confirmation_identity(self):
        with tempfile.TemporaryDirectory() as td:
            apps = self.make_apps(td)
            bot = NS(id=12, get_chat=AsyncMock(return_value=NS(id=-50, type="group", title="Group")),
                     get_chat_member=AsyncMock(side_effect=[NS(status="administrator", can_manage_chat=True),
                                                            NS(status="administrator")]),
                     send_message=AsyncMock(return_value=NS(message_id=200)))
            self.assertIn("过期", await apps.submit(9, "123", bot, 87))
            self.assertEqual(await apps.submit(9, "123", bot, 88), "申请已保存，可在“我的申请”查看进度。")
            self.assertEqual(len(apps._state["rows"]), 1)
            row = next(iter(apps._state["rows"].values()))
            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["refs"], {"1": 200, "2": 200})
            self.assertNotIn(9, apps.sessions)

    async def test_pending_duplicate_coalesces_user_and_decline_cooldown_blocks_resubmit(self):
        with tempfile.TemporaryDirectory() as td:
            apps = self.make_apps(td)
            token = "a" * 20
            apps._state["rows"][token] = dict(kind="group", cid=-50, title="Group", users=[8],
                status="pending", refs={}, notified=[], cleared=[], created=1)
            apps.verify = AsyncMock(return_value="Group")
            apps.deliver = AsyncMock()
            bot = NS()
            await apps.submit(9, "123", bot, 88)
            self.assertEqual(apps._state["rows"][token]["users"], [8, 9])
            apps.sessions[9] = dict(kind="group", rid=123, expires=9999999999, cid=-50, title="Group",
                                    confirmation_message_id=88)
            apps._state["rows"][token].update(status="declined", decided=__import__("time").time())
            self.assertIn("一小时", await apps.submit(9, "123", bot, 88))
            self.assertEqual(apps.verify.await_count, 2)

    async def test_delivery_retries_failed_admin_and_user_notification(self):
        with tempfile.TemporaryDirectory() as td:
            apps = ChatApplications(Path(td) / "apps.json", {1}, set(), set(), Mock())
            token = "b" * 20
            apps._state["rows"][token] = dict(kind="group", cid=-5, title="G", users=[7], status="pending",
                refs={}, notified=[], cleared=[])
            bot = NS(send_message=AsyncMock(side_effect=[TelegramError("offline"), NS(message_id=9),
                                                        TelegramError("offline"), NS(message_id=10)]),
                     edit_message_text=AsyncMock())
            await apps.deliver(bot, token)
            self.assertEqual(apps._state["rows"][token]["refs"], {})
            await apps.deliver(bot, token)
            self.assertEqual(apps._state["rows"][token]["refs"], {"1": 9})
            apps._state["rows"][token]["status"] = "approved"
            await apps.deliver(bot, token)
            self.assertEqual(apps._state["rows"][token]["cleared"], ["1"])
            self.assertEqual(apps._state["rows"][token]["notified"], [])
            await apps.deliver(bot, token)
            self.assertEqual(apps._state["rows"][token]["notified"], [7])


class IdentityEdgeTests(unittest.TestCase):
    def test_invalid_update_records_are_ignored_and_entries_normalize_ids(self):
        with tempfile.TemporaryDirectory() as td:
            directory = IdentityDirectory(Path(td) / "cache.json")
            self.assertFalse(directory.remember_user(NS(id=True, first_name="Bad")))
            self.assertFalse(directory.remember_chat(NS(id=0, type="channel", title="Bad")))
            directory.remember_user(NS(id=4, first_name=" Ada ", last_name="Lovelace", username="bad/name"))
            entry, = directory.entries([4, "004", 0], "user")
            self.assertEqual(entry["label"], "Ada Lovelace · 4")
            self.assertEqual(entry["url"], "tg://user?id=4")

    def test_remember_update_only_persists_allowlisted_identity(self):
        with tempfile.TemporaryDirectory() as td:
            directory = IdentityDirectory(Path(td) / "cache.json")
            update = NS(effective_user=NS(id=10, first_name="Allowed", last_name="", username=None),
                        effective_chat=NS(id=-99, type="group", title="Unrelated"))
            directory.remember_update(update, {10}, {-1})
            self.assertEqual(set(directory.users), {"10"})
            self.assertEqual(directory.chats, {})


if __name__ == "__main__":
    unittest.main()
