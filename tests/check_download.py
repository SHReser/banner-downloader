import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import downloader

class FakeResponse:
    def __init__(self, status=200, body=b"", headers=None, chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self._chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size=0):
        if self._chunks is not None:
            yield from self._chunks
        else:
            yield self._body

    def close(self):
        self.closed = True

class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []
        self.resolve_redirects = lambda *a, **k: iter(())
        self.closed = False

    def get(self, url, **kwargs):
        self.urls.append(url)
        if not self.responses:
            raise AssertionError("unexpected request")
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    def close(self):
        self.closed = True

class DownloadHelpersTest(unittest.TestCase):
    def setUp(self):
        self.dns = patch("downloader.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def test_extract_banner_id_handles_raw_links_and_rejects_non_http(self):
        self.assertEqual(downloader.extract_banner_id("  abc-12  "), "abc-12")
        self.assertEqual(downloader.extract_banner_id("https://example.test/banner/a%2Db?x=/bnrs/no"), "a-b")
        self.assertEqual(downloader.extract_banner_id("https://example.test/legacy-id"), "legacy-id")
        self.assertIsNone(downloader.extract_banner_id("ftp://example.test/banner/id"))
        self.assertIsNone(downloader.extract_banner_id(None))

    def test_sanitize_filename_truncates_utf8_and_reserved_names(self):
        self.assertEqual(downloader.sanitize_filename("CON.txt"), "_CON.txt")
        self.assertEqual(downloader.sanitize_filename("a/b\\c\x00"), "a_b_c_")
        value = downloader.sanitize_filename("界" * 100)
        self.assertLessEqual(len(value.encode("utf-8")), 180)

    def test_transfer_fetch_retries_transient_status_then_returns_body(self):
        session = FakeSession([FakeResponse(status=503), FakeResponse(body=b"ok", headers={"Content-Length": "2"})])
        transfer = downloader._Transfer(session, None, downloader.time.monotonic() + 5)
        with patch.object(transfer, "wait") as wait:
            result = transfer.fetch("https://x.test/file", 10, lambda c: b"".join(c), "failed")
        self.assertEqual(result, b"ok")
        self.assertEqual(len(session.urls), 2)
        wait.assert_called_once_with(0.5)

    def test_transfer_fetch_rejects_declared_or_streamed_oversize(self):
        session = FakeSession([FakeResponse(headers={"Content-Length": "11"})])
        transfer = downloader._Transfer(session, None, downloader.time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadError):
            transfer.fetch("https://x.test/file", 10, lambda c: b"".join(c), "failed")
        session = FakeSession([FakeResponse(chunks=[b"123", b"456"])])
        transfer = downloader._Transfer(session, None, downloader.time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadError):
            transfer.fetch("https://x.test/file", 5, lambda c: b"".join(c), "failed")

    def test_transfer_fetch_maps_access_and_not_found_statuses(self):
        for status, text in ((401, "来源限制访问"), (404, "来源文件不存在"), (418, "failed")):
            session = FakeSession([FakeResponse(status=status)])
            transfer = downloader._Transfer(session, None, downloader.time.monotonic() + 5)
            with self.assertRaisesRegex(downloader.DownloadError, text):
                transfer.fetch("https://x.test/file", 10, lambda c: b"", "failed")

    def test_transfer_fetch_honors_cancellation_before_request(self):
        event = threading.Event(); event.set()
        session = FakeSession([])
        transfer = downloader._Transfer(session, event, downloader.time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadCancelled):
            transfer.fetch("https://x.test/file", 10, lambda c: b"", "failed")
        self.assertEqual(session.urls, [])

class DownloadBannerTest(unittest.TestCase):
    def setUp(self):
        self.dns = patch("downloader.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def _run(self, tmp, responses, **kwargs):
        session = FakeSession(responses)
        with patch("downloader.requests.Session", return_value=session):
            result = downloader.download_banner("https://example.test/banner/demo", Path(tmp), timeout_seconds=10, **kwargs)
            return result, session

    def test_download_banner_publishes_archive_and_keeps_description(self):
        payload = {"title": "Demo", "missions": {"2": {"title": "Task", "description": "desc", "picture": "https://img.test/a"}}}
        with TemporaryDirectory() as tmp:
            result, session = self._run(tmp, [FakeResponse(body=json.dumps(payload).encode()), FakeResponse(body=b"\x89PNG\r\n\x1a\nimage")])
            self.assertEqual(result.image_count, 1)
            self.assertEqual(result.missing_images, 0)
            self.assertTrue(result.zip_path.exists())
            import zipfile
            with zipfile.ZipFile(result.zip_path) as archive:
                self.assertEqual(archive.read("03_Task.txt"), b"desc")
                self.assertIn("03_Task.png", archive.namelist())
            self.assertTrue(session.closed)

    def test_download_banner_rejects_invalid_payload_and_leaves_no_archive(self):
        session = FakeSession([FakeResponse(body=b"[]")])
        with patch("downloader.requests.Session", return_value=session):
            with TemporaryDirectory() as tmp:
                with self.assertRaises(downloader.DownloadError):
                    downloader.download_banner("demo", Path(tmp), timeout_seconds=10)
                self.assertEqual(list(Path(tmp).glob("*.zip")), [])

if __name__ == "__main__":
    unittest.main()
