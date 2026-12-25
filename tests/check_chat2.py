"""Focused offline boundary tests for chat application UI and recovery paths."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telegram.error import TelegramError
from chat_applications import ChatApplications, VerificationError


def private_update(uid=7, *, chat_type="private"):
    return NS(effective_chat=NS(type=chat_type, id=uid),
              effective_user=NS(id=uid, is_bot=False))


def apps_at(path, admins=()):
    return ChatApplications(path, set(admins), set(), set(), Mock())


class PickerSharedTests(unittest.IsolatedAsyncioTestCase):
    async def test_picker_denies_nonprivate_and_replaces_existing_session(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            bot = NS(send_message=AsyncMock())
            context = NS(bot=bot)
            apps.sessions[7] = {"rid": 1, "expires": 9999999999, "kind": "channel"}
            await apps.picker(private_update(chat_type="group"), context, "group")
            bot.send_message.assert_not_awaited()
            with patch("chat_applications.secrets.randbelow", return_value=42):
                await apps.picker(private_update(), context, "group")
            self.assertEqual(apps.sessions[7]["rid"], 43)
            self.assertEqual(apps.sessions[7]["kind"], "group")
            bot.send_message.assert_awaited_once()
            self.assertIn("群组", bot.send_message.await_args.args[1])

    async def test_picker_evicts_expired_oldest_and_caps_live_sessions(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            apps.sessions[1] = {"expires": 0}
            apps.sessions[2] = {"expires": 9999999999}
            context = NS(bot=NS(send_message=AsyncMock()))
            with patch("chat_applications.secrets.randbelow", return_value=1):
                await apps.picker(private_update(3), context, "channel")
            self.assertNotIn(1, apps.sessions)
            self.assertIn(2, apps.sessions)
            self.assertTrue(apps.sessions[3]["expires"] > 0)

    async def test_shared_rejects_absent_expired_mismatched_and_consumed_sessions(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            send = AsyncMock()
            context = NS(bot=NS(send_message=send))
            for session, req in [(None, 4), ({"rid": 4, "expires": 0}, 4),
                                 ({"rid": 4, "expires": 9999999999}, 5),
                                 ({"rid": 4, "expires": 9999999999, "cid": -1}, 4)]:
                if session is None:
                    apps.sessions.pop(7, None)
                else:
                    apps.sessions[7] = session
                update = private_update()
                update.effective_message = NS(chat_shared=NS(request_id=req, chat_id=-9))
                await apps.shared(update, context)
            self.assertEqual(send.await_count, 4)
            self.assertTrue(all("失效" in call.args[1] for call in send.await_args_list))

    async def test_shared_retries_verification_errors_then_records_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            apps.sessions[7] = {"kind": "group", "rid": 9, "expires": 9999999999}
            apps.verify = AsyncMock(side_effect=[VerificationError("权限不足"), "Test group"])
            send = AsyncMock(return_value=NS(message_id=77))
            context = NS(bot=NS(send_message=send))
            update = private_update()
            update.effective_message = NS(chat_shared=NS(request_id=9, chat_id=-9))
            await apps.shared(update, context)
            self.assertNotIn("cid", apps.sessions[7])
            self.assertIn("权限不足", send.await_args.args[1])
            await apps.shared(update, context)
            self.assertEqual(apps.sessions[7]["cid"], -9)
            self.assertEqual(apps.sessions[7]["confirmation_message_id"], 77)
            self.assertEqual(apps.verify.await_count, 2)


class CallbackAndStorageTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_table_handles_bad_action_actor_row_and_reference(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json", admins={1})
            token = "x" * 20
            apps._state["rows"][token] = {"kind": "group", "cid": -5, "title": "G",
                "users": [7], "status": "pending", "refs": {"1": 44},
                "notified": [], "cleared": []}
            cases = [(1, "chatapp:approve:" + token, 45, "private", "nochange"),
                     (2, "chatapp:approve:" + token, 44, "private", "nochange"),
                     (1, "chatapp:bogus:" + token, 44, "private", "nochange"),
                     (1, "chatapp:approve:" + token, 44, "group", "nochange"),
                     (1, "chatapp:approve:" + "z" * 20, 44, "private", "nochange")]
            for uid, data, mid, chat_type, _ in cases:
                query = NS(data=data, message=NS(message_id=mid, chat=NS(id=uid)), answer=AsyncMock())
                update = private_update(uid, chat_type=chat_type)
                update.callback_query = query
                context = NS(bot=NS(send_message=AsyncMock()))
                await apps.callback(update, context)
                self.assertEqual(apps._state["rows"][token]["status"], "pending")
                query.answer.assert_awaited_once()

    async def test_callback_bad_shape_and_page_value_are_acknowledged(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            for data in ("chatapp:bad", "chatapp:page:nope"):
                q = NS(data=data, message=None, answer=AsyncMock())
                update = private_update(); update.callback_query = q
                context = NS(bot=NS(send_message=AsyncMock()))
                await apps.callback(update, context)
                q.answer.assert_awaited_once()

    def test_save_is_copy_on_commit_and_invalid_loaded_row_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            apps = apps_at(path)
            original = apps._state
            with patch.object(apps, "_commit", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    apps.save("a" * 20, kind="group")
            self.assertIs(apps._state, original)
            self.assertEqual(apps._state["rows"], {})
            path.write_text(json.dumps({"version": 1, "rows": {"b" * 20: {"kind": "group",
                "cid": -3, "title": "G", "status": "pending", "users": [True],
                "refs": {}, "notified": [], "cleared": []}}}))
            with self.assertRaises(ValueError):
                apps_at(path)


class MineRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_mine_clamps_pages_and_shows_permission_removed_status(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            rows = {}
            for i in range(10):
                rows[f"{i:020d}"] = {"kind": "group", "cid": -2 if i == 0 else -i-10,
                    "title": f"G{i}", "status": "approved" if i == 0 else "pending",
                    "users": [7], "refs": {}, "notified": [], "cleared": []}
            apps._state["rows"] = rows
            context = NS(bot=NS(send_message=AsyncMock()))
            await apps.mine(private_update(), context, page=999)
            text = context.bot.send_message.await_args.args[1]
            self.assertIn("G0", text)
            self.assertIn("上一页", str(context.bot.send_message.await_args.kwargs["reply_markup"]))
            await apps.mine(private_update(), context, page=-9)
            self.assertIn("G9", context.bot.send_message.await_args.args[1])

    async def test_mine_empty_nonprivate_and_recovery_error_continuation(self):
        with tempfile.TemporaryDirectory() as td:
            apps = apps_at(Path(td) / "state.json")
            context = NS(bot=NS(send_message=AsyncMock()))
            await apps.mine(private_update(chat_type="group"), context)
            self.assertEqual(context.bot.send_message.await_count, 0)
            await apps.mine(private_update(), context)
            self.assertIn("暂无", context.bot.send_message.await_args.args[1])
            apps._state["rows"] = {f"{i:020d}": {"status": "pending"} for i in range(6)}
            apps.deliver = AsyncMock(side_effect=[TelegramError("offline"), None, None, None, None])
            await apps.recover(NS())
            self.assertEqual(apps.deliver.await_count, 5)
            self.assertEqual(apps.offset, 5)


if __name__ == "__main__":
    unittest.main()
