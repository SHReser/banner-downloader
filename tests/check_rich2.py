import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from telegram.error import BadRequest
import rich_delivery as rd


def job(**changes):
    values = dict(cancel_event=asyncio.Event(), status_lock=asyncio.Lock(), status_sealed=False,
                  delivery_complete=False, sent_parts=0, delivery_message_id=None, upload_started=False,
                  total_parts=0, banner_id="Banner-42", chat_id=None, inline_message_id="inline-id",
                  reply_to_message_id=None, message_thread_id=None)
    values.update(changes)
    return NS(**values)


def ack(**changes):
    value = {"chat": {"id": -90, "type": "channel"}, "message_id": 7,
             "document": {"file_id": "fid", "file_unique_id": "uniq",
                          "file_name": "part.zip", "file_size": 3}}
    value.update(changes)
    return value


class StorageAckTests(unittest.TestCase):
    def test_private_channel_predicate_rejects_public_or_mismatched_chat(self):
        cases = [({"id": -90, "type": "channel"}, True),
                 ({"id": -90, "type": "channel", "username": "public"}, False),
                 ({"id": -90, "type": "channel", "active_usernames": ["alias"]}, False),
                 ({"id": "-90", "type": "channel"}, False),
                 ({"id": -91, "type": "channel"}, False),
                 ({"id": -90, "type": "group"}, False),
                 (None, False)]
        for chat, expected in cases:
            with self.subTest(chat=chat):
                self.assertEqual(rd._private_channel(chat, -90), expected)

    def test_ack_rejects_each_wrong_identity_or_metadata_family(self):
        cases = [
            (None, []),
            ({"chat": {"id": -91, "type": "channel"}}, []),
            (ack(message_id=0), []), (ack(message_id=True), []), (ack(message_id=7), [7]),
            (ack(has_protected_content=False), []), (ack(forward_origin={"type": "user"}), []),
            (ack(sender_chat={"id": -91}), []),
            (ack(**{"from": {"is_bot": False, "id": 5}}), []),
            (ack(document={"file_id": "fid", "file_unique_id": "uniq",
                        "file_name": "wrong.zip", "file_size": 3}), []),
            (ack(document={"file_id": "fid", "file_unique_id": "uniq",
                        "file_name": "part.zip", "file_size": True}), []),
            (ack(document={"file_id": "fid", "file_unique_id": "uniq",
                        "file_name": "part.zip"}), []),
        ]
        for receipt, known in cases:
            with self.subTest(receipt=receipt):
                with self.assertRaises(RuntimeError):
                    rd._storage_ack(NS(id=5), receipt, -90, known, ("part.zip", 3))

    def test_ack_accepts_optional_bot_actor_and_sender_when_matching(self):
        result = ack(sender_chat={"id": -90}, **{"from": {"is_bot": True, "id": 5}})
        mid, ref = rd._storage_ack(NS(id=5), result, -90, [], ("part.zip", 3))
        self.assertEqual(mid, 7)
        self.assertEqual((ref.file_id, ref.file_unique_id), ("fid", "uniq"))


class InlineStagingTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_channel_settings_and_untrusted_chat_stop_before_upload(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.zip"; p.write_bytes(b"abc")
            for channel_id in (None, 90, True, "-90"):
                with self.subTest(channel_id=channel_id):
                    api = NS(get_chat=AsyncMock())
                    with self.assertRaises(ValueError):
                        await rd._inline(api, job(), [p], ((p.name, 3),), {}, channel_id, None)
                    api.get_chat.assert_not_awaited()
            api = NS(get_chat=AsyncMock(return_value={"id": -90, "type": "channel", "username": "public"}))
            with self.assertRaisesRegex(ValueError, "not the requested private channel"):
                await rd._inline(api, job(), [p], ((p.name, 3),), {}, -90, None)
            api.get_chat.assert_awaited_once_with(chat_id=-90)

    async def test_staging_size_change_and_upload_failure_clean_valid_receipts(self):
        with TemporaryDirectory() as tmp:
            p1, p2 = Path(tmp) / "one.zip", Path(tmp) / "two.zip"
            p1.write_bytes(b"one"); p2.write_bytes(b"two")
            paths = [p1, p2]; meta = ((p1.name, 3), (p2.name, 3))
            private = {"id": -90, "type": "channel"}
            good = {"chat": private, "message_id": 11, "has_protected_content": True,
                    "document": {"file_id": "a", "file_unique_id": "ua", "file_name": p1.name, "file_size": 3}}
            api = NS(id=5, get_chat=AsyncMock(return_value=private),
                     send_document=AsyncMock(side_effect=[good, OSError("stage failed")]),
                     delete_message=AsyncMock(return_value=True))
            with patch.object(rd, "_edit_inline_bundle", new=AsyncMock(return_value="inline-id")):
                with self.assertRaisesRegex(OSError, "stage failed"):
                    await rd._inline(api, job(), paths, meta, {}, -90, None)
            api.delete_message.assert_awaited_once_with(chat_id=-90, message_id=11)
            self.assertEqual(api.send_document.await_count, 2)
            api.send_document.reset_mock(); api.delete_message.reset_mock()
            p1.write_bytes(b"changed-size")
            with self.assertRaisesRegex(ValueError, "changed after preparation"):
                await rd._inline(api, job(), paths, meta, {}, -90, None)
            api.send_document.assert_not_awaited()
            api.delete_message.assert_not_awaited()

    async def test_cancel_before_staging_does_not_query_or_upload(self):
        with TemporaryDirectory() as tmp:
            p = Path(tmp) / "p.zip"; p.write_bytes(b"x")
            current = job(); current.cancel_event.set()
            api = NS(get_chat=AsyncMock())
            with self.assertRaises(asyncio.CancelledError):
                await rd._inline(api, current, [p], ((p.name, 1),), {}, -90, None)
            api.get_chat.assert_not_awaited()


class CachedExceptionTests(unittest.IsolatedAsyncioTestCase):
    def entry(self):
        return {"banner_id": "Banner-42", "title": "T", "image_count": 1, "missing_images": 0,
                "parts": [{"file_id": "fid", "file_unique_id": "uniq", "filename": "p.zip", "size": 3}]}

    async def test_only_explicit_bad_cached_file_before_commit_becomes_fallback_signal(self):
        rows = [("file_id_invalid", 0, False), ("wrong remote file", 0, False),
                ("message cannot be edited", 0, False), ("file reference expired", 1, False),
                ("file reference invalid", 0, True)]
        for text, sent_parts, complete in rows:
            with self.subTest(text=text, sent_parts=sent_parts, complete=complete):
                current = job(chat_id=4, inline_message_id=None, sent_parts=sent_parts, delivery_complete=complete)
                error = BadRequest(text)
                with patch.object(rd, "_ordinary", new=AsyncMock(side_effect=error)):
                    if sent_parts or complete or text == "message cannot be edited":
                        with self.assertRaises(BadRequest):
                            await rd.deliver_cached(NS(), current, self.entry())
                    else:
                        with self.assertRaises(rd.CachedFileUnavailable) as caught:
                            await rd.deliver_cached(NS(), current, self.entry())
                        self.assertIs(caught.exception.__cause__, error)
                        self.assertFalse(current.upload_started)

    async def test_wrong_banner_and_ambiguous_destination_are_not_cache_fallback(self):
        current = job(chat_id=0, inline_message_id="inline")
        with self.assertRaisesRegex(ValueError, "does not match"):
            await rd.deliver_cached(NS(), current, dict(self.entry(), banner_id="different"))
        current.chat_id = None; current.inline_message_id = "  "
        with self.assertRaisesRegex(ValueError, "Ambiguous cached"):
            await rd.deliver_cached(NS(), current, self.entry())

    async def test_inline_edit_unknown_result_marks_delivery_unconfirmed(self):
        current = job()
        current.upload_started = True
        bot = NS(do_api_request=AsyncMock(side_effect=TimeoutError('transport')))
        with self.assertRaises(TimeoutError):
            await rd._edit_inline_bundle(bot, current, (rd.bundle.PartRef('f', 'u'),), (('part.zip', 3),), {
                'title': 'x', 'banner_id': current.banner_id, 'image_count': 0, 'missing_images': 0})
        self.assertTrue(current.delivery_unconfirmed)

    async def test_corrupt_cached_metadata_and_cancel_do_not_become_file_fallback(self):
        current = job(chat_id=4, inline_message_id=None)
        corrupt = self.entry()
        corrupt["parts"][0]["file_id"] = ""
        with self.assertRaises(RuntimeError):
            await rd.deliver_cached(NS(), current, corrupt)
        current.cancel_event.set()
        with self.assertRaises(asyncio.CancelledError):
            await rd.deliver_cached(NS(), current, self.entry())


if __name__ == "__main__":
    unittest.main()
