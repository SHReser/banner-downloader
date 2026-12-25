import asyncio
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import upload_parts
import bundle_message
import document_delivery


class UploadPartsTests(unittest.TestCase):
    def archive(self, root, name, entries, comment=b''):
        path = Path(root) / name
        with zipfile.ZipFile(path, 'w', compression=zipfile.ZIP_STORED) as zf:
            zf.comment = comment
            for filename, data in entries:
                zf.writestr(filename, data)
        return path

    def test_small_archive_reused_without_rewrite(self):
        with tempfile.TemporaryDirectory() as td:
            src = self.archive(td, 'ok.zip', [('a.txt', b'abc')])
            result = upload_parts.prepare_uploads(src, max_bytes=1024)
            self.assertEqual(result.paths, (src,))
            self.assertFalse(result.repacked)
            self.assertEqual(result.entry_count, 1)

    def test_large_archive_repacked_in_order_with_safe_name(self):
        with tempfile.TemporaryDirectory() as td:
            src = self.archive(td, 'CON?.zip', [('a.txt', b'a'*300), ('b.txt', b'b'*300)])
            result = upload_parts.prepare_uploads(src, max_bytes=240)
            self.assertTrue(result.repacked)
            self.assertGreaterEqual(len(result.paths), 2)
            self.assertTrue(all(p.stat().st_size <= 240 for p in result.paths))
            self.assertTrue(all(p.name.startswith('CON__part') for p in result.paths))
            contents = []
            for part in result.paths:
                with zipfile.ZipFile(part) as zf:
                    contents.extend((i.filename, zf.read(i)) for i in zf.infolist())
            self.assertEqual(contents, [('a.txt', b'a'*300), ('b.txt', b'b'*300)])
            self.assertEqual(result.total_bytes, sum(p.stat().st_size for p in result.paths))

    def test_reject_invalid_limits_unsafe_names_and_encryption_flag(self):
        with tempfile.TemporaryDirectory() as td:
            src = self.archive(td, 'x.zip', [('../bad', b'x')])
            with self.assertRaises(upload_parts.UploadPreparationError):
                upload_parts.prepare_uploads(src, max_bytes=21)
            with self.assertRaises(upload_parts.UploadPreparationError):
                upload_parts.prepare_uploads(src, max_bytes=1024)
            safe = self.archive(td, 'encrypted.zip', [('a', b'x')])
            with zipfile.ZipFile(safe) as zf:
                info = zf.infolist()[0]
                info.flag_bits |= 1
                with self.assertRaises(upload_parts.UploadPreparationError):
                    upload_parts._validate_entry(info)

    def test_oversized_single_entry_cleans_temp_directory(self):
        with tempfile.TemporaryDirectory() as td:
            src = self.archive(td, 'one.zip', [('a', b'x'*500)])
            with self.assertRaises(upload_parts.UploadPreparationError):
                upload_parts.prepare_uploads(src, max_bytes=100)
            self.assertEqual(list(Path(td).glob('.upload-parts-*')), [])
            self.assertTrue(src.exists())

    def test_cancel_before_work_leaves_original_intact(self):
        with tempfile.TemporaryDirectory() as td:
            src = self.archive(td, 'x.zip', [('a', b'abc')])
            event = SimpleNamespace(is_set=lambda: True)
            with self.assertRaises(upload_parts.UploadPreparationCancelled):
                upload_parts.prepare_uploads(src, cancel_event=event)
            self.assertTrue(src.exists())


class BundleMessageTests(unittest.IsolatedAsyncioTestCase):
    def test_payload_final_partial_and_validation(self):
        data = bundle_message.rich_payload(['F'], ['part.zip'], total=1, title='A-B',
                                           banner_id='id', image_count=2, missing_images=1)
        self.assertIn('部分下载完成', data['html'])
        self.assertIn('card:done:start', data['html'])
        self.assertEqual(data['media'][0]['media']['media'], 'F')
        with self.assertRaises(ValueError):
            bundle_message.rich_payload([], [], total=0, title='x', banner_id='id', image_count=0, missing_images=0)

    async def test_append_rejects_changed_file_before_api(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'p.zip'; path.write_bytes(b'x')
            bot = SimpleNamespace(do_api_request=AsyncMock())
            with self.assertRaises(ValueError):
                await bundle_message.append_part(bot, chat_id=1, message_id=None, previous=(), path=path,
                    index=1, total=1, title='x', banner_id='id', image_count=0, missing_images=0,
                    metadata=(('p.zip', 2),))
            bot.do_api_request.assert_not_awaited()

    async def test_ack_rejects_missing_or_wrong_order_receipt(self):
        args = dict(chat_id=7, message_id=11, metadata=(('a.zip', 10),), thread=None)
        with self.assertRaises(RuntimeError):
            bundle_message._ack({'message_id': 11, 'chat': {'id': 7}, 'rich_message': {'blocks': []}},
                                previous=(), **args)
        result = {'message_id': 11, 'chat': {'id': 7}, 'rich_message': {'blocks': [
            {'type': 'document', 'document': {'file_id': 'new', 'file_unique_id': 'u',
             'file_name': 'a.zip', 'file_size': 10}}]}}
        mid, refs = bundle_message._ack(result, previous=(), **args)
        self.assertEqual((mid, refs[0].file_id), (11, 'new'))


class DocumentDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_retry_then_success_and_absent(self):
        msg = SimpleNamespace(delete=AsyncMock(side_effect=[document_delivery.RetryAfter(0), True]))
        self.assertTrue(await document_delivery.delete_message(msg))
        self.assertEqual(msg.delete.await_count, 2)
        absent = SimpleNamespace(delete=AsyncMock(side_effect=document_delivery.BadRequest('Message to delete not found')))
        self.assertTrue(await document_delivery.delete_message(absent))

    async def test_delete_gives_up_on_long_retry_or_network_error(self):
        msg = SimpleNamespace(delete=AsyncMock(side_effect=document_delivery.RetryAfter(4)))
        self.assertFalse(await document_delivery.delete_message(msg))
        net = SimpleNamespace(delete=AsyncMock(side_effect=[document_delivery.NetworkError('x'), True]))
        self.assertTrue(await document_delivery.delete_message(net))


if __name__ == '__main__':
    unittest.main()
