import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bundle_message
import document_delivery


def job(status=None, chat_id=7, reply=99):
    status = status or {'message_id': 10, 'chat': {'id': chat_id}, 'text': 'progress'}
    return SimpleNamespace(status_message=status, chat_id=chat_id, reply_to_message_id=reply,
                           message_thread_id=None, cancel_event=asyncio.Event(),
                           status_lock=asyncio.Lock(), status_sealed=False, upload_started=False)


class ReceiptValidationTests(unittest.TestCase):
    def test_status_id_rejects_invalid_identity_table(self):
        cases = [
            ({'message_id': 0, 'chat': {'id': 7}}, 'zero id'),
            ({'message_id': 99, 'chat': {'id': 7}}, 'reply collision'),
            ({'message_id': 10, 'chat': {'id': 8}}, 'wrong chat'),
            ({'message_id': 10, 'chat_id': 8}, 'wrong chat_id'),
        ]
        for status, label in cases:
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    document_delivery.status_id(job(status))

    def test_receipt_rejects_missing_or_mismatched_fields(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job()
            base = {'message_id': 20, 'chat': {'id': 7},
                    'document': {'file_id': 'fid', 'file_name': 'a.zip', 'file_size': 3}}
            no_name = {**base, 'document': {'file_id': 'fid', 'file_size': 3}}
            self.assertEqual(document_delivery._receipt(no_name, j, path, edited=False), 20)
            cases = [
                ({}, 'missing document'),
                ({**base, 'message_id': 99}, 'wrong message'),
                ({**base, 'chat': {'id': 8}}, 'wrong chat'),
                ({**base, 'document': {'file_id': ''}}, 'missing file id'),
                ({**base, 'document': {'file_id': 'fid', 'file_name': 'other.zip', 'file_size': 3}}, 'wrong name'),
                ({**base, 'document': {'file_id': 'fid', 'file_name': 'a.zip', 'file_size': 4}}, 'wrong size'),
            ]
            for result, label in cases:
                with self.subTest(label=label):
                    with self.assertRaises((RuntimeError, ValueError)):
                        document_delivery._receipt(result, j, path, edited=False)

    def test_receipt_accepts_edit_and_send_only_with_expected_message_relation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job()
            doc = {'file_id': 'fid', 'file_name': 'a.zip', 'file_size': 3}
            self.assertEqual(document_delivery._receipt(
                {'message_id': 10, 'chat': {'id': 7}, 'document': doc}, j, path, edited=True), 10)
            self.assertEqual(document_delivery._receipt(
                {'message_id': 20, 'chat': {'id': 7}, 'document': doc}, j, path, edited=False), 20)
            with self.assertRaises(RuntimeError):
                document_delivery._receipt(
                    {'message_id': 10, 'chat': {'id': 7}, 'document': doc}, j, path, edited=False)


class PutSingleRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_send_after_definitive_edit_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job(); bot = SimpleNamespace(
                edit_message_media=AsyncMock(side_effect=document_delivery.BadRequest('Message can not be edited')),
                send_document=AsyncMock(return_value={'message_id': 20, 'chat': {'id': 7},
                    'document': {'file_id': 'fid', 'file_name': 'a.zip', 'file_size': 3}}))
            with patch.object(document_delivery, 'can_replace', return_value=True), \
                 patch.object(document_delivery, '_final_keyboard', return_value=None):
                self.assertEqual(await document_delivery.put_single(bot, j, path, 'caption'), 20)
            bot.edit_message_media.assert_awaited_once()
            bot.send_document.assert_awaited_once()
            self.assertTrue(j.upload_started)

    async def test_non_editable_error_is_not_fallback_and_cancel_prevents_upload(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job(); bot = SimpleNamespace(edit_message_media=AsyncMock(
                side_effect=document_delivery.BadRequest('message is not modified')), send_document=AsyncMock())
            with patch.object(document_delivery, 'can_replace', return_value=True), \
                 patch.object(document_delivery, '_final_keyboard', return_value=None):
                with self.assertRaises(document_delivery.BadRequest):
                    await document_delivery.put_single(bot, j, path, 'caption')
            bot.send_document.assert_not_awaited()
            j2 = job(); j2.cancel_event.set(); bot2 = SimpleNamespace(send_document=AsyncMock())
            with patch.object(document_delivery, 'can_replace', return_value=False), \
                 patch.object(document_delivery, '_final_keyboard', return_value=None):
                with self.assertRaises(asyncio.CancelledError):
                    await document_delivery.put_single(bot2, j2, path, 'caption')
            bot2.send_document.assert_not_awaited()

    async def test_send_receipt_mismatch_is_propagated(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job(); bot = SimpleNamespace(send_document=AsyncMock(return_value={
                'message_id': 20, 'chat': {'id': 7},
                'document': {'file_id': 'fid', 'file_name': 'wrong.zip', 'file_size': 3}}))
            with patch.object(document_delivery, 'can_replace', return_value=False), \
                 patch.object(document_delivery, '_final_keyboard', return_value=None):
                with self.assertRaises(RuntimeError):
                    await document_delivery.put_single(bot, j, path, 'caption')
            self.assertTrue(j.upload_started)

    async def test_send_unknown_result_marks_delivery_unconfirmed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'a.zip'; path.write_bytes(b'abc')
            j = job(); bot = SimpleNamespace(send_document=AsyncMock(side_effect=TimeoutError('transport')))
            with patch.object(document_delivery, 'can_replace', return_value=False), \
                 patch.object(document_delivery, '_final_keyboard', return_value=None):
                with self.assertRaises(TimeoutError):
                    await document_delivery.put_single(bot, j, path, 'caption')
            self.assertTrue(j.delivery_unconfirmed)


class BundleAckBoundaryTests(unittest.TestCase):
    def receipt(self, blocks, *, mid=4, chat=8, thread=None):
        result = {'message_id': mid, 'chat': {'id': chat}, 'rich_message': {'blocks': blocks}}
        if thread is not None:
            result['message_thread_id'] = thread
        return result

    def doc(self, uid='u', name='a.zip', size=2):
        return {'type': 'document', 'document': {'file_id': 'fid', 'file_unique_id': uid,
                'file_name': name, 'file_size': size}}

    def test_ack_table_rejects_wrong_thread_count_and_previous_order(self):
        previous = (bundle_message.PartRef('old', 'old-u'),)
        metadata = (('a.zip', 2), ('b.zip', 2))
        cases = [
            (self.receipt([self.doc()], thread=3), 3, 'wrong thread'),
            (self.receipt([self.doc()]), 3, 'missing thread'),
            (self.receipt([self.doc(), self.doc('u2', 'b.zip')]), None, 'message mismatch'),
            (self.receipt([self.doc('different')]), None, 'missing previous identity'),
        ]
        for result, thread, label in cases:
            with self.subTest(label=label):
                with self.assertRaises(RuntimeError):
                    bundle_message._ack(result, chat_id=8, message_id=4, previous=previous,
                                        metadata=metadata[:len(result['rich_message']['blocks'])], thread=thread)

    def test_document_ref_metadata_is_optional_unless_present(self):
        ref = bundle_message.document_ref({'file_id': 'f', 'file_unique_id': 'u'},
                                          filename='a.zip', size=2)
        self.assertEqual(ref, bundle_message.PartRef('f', 'u'))
        with self.assertRaises(RuntimeError):
            bundle_message.document_ref({'file_id': 'f', 'file_unique_id': 'u', 'file_size': 3},
                                        filename='a.zip', size=2, require_metadata=True)


if __name__ == '__main__':
    unittest.main()
