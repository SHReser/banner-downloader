import threading
import time
import unittest
from unittest.mock import patch
import downloader

class Resp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status; self.headers = headers or {}; self.body = body; self.closed = False
        self.raw = None
    def iter_content(self, chunk_size=0): yield self.body
    def close(self): self.closed = True

class Session:
    def __init__(self, responses):
        self.responses = list(responses); self.urls = []; self.closed = False
        self.resolve_redirects = lambda *a, **k: iter(())
    def get(self, url, **kw):
        self.urls.append(url)
        value = self.responses.pop(0)
        if isinstance(value, BaseException): raise value
        return value
    def close(self): self.closed = True

class HttpBranches(unittest.TestCase):
    def setUp(self):
        self.dns = patch("downloader.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("8.8.8.8", 443))])
        self.dns.start()
        self.addCleanup(self.dns.stop)

    def test_all_image_signatures_table(self):
        cases = [(b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"), (b"GIF89a", ".gif"), (b"RIFFxxxxWEBP", ".webp"), (b"BMxx", ".bmp"), (b"II*\x00", ".tiff"), (b"MM\x00*", ".tiff"), (b"\x00\x00\x01\x00", ".ico"), (b"xxxxftypavif", ".avif"), (b"xxxxftypavis", ".avif"), (b"unknown", None)]
        for header, expected in cases:
            with self.subTest(header=header): self.assertEqual(downloader._image_extension(header), expected)

    def test_redirects_are_followed_and_intermediate_closed(self):
        first = Resp(302, b"ignored", {"Location": "/next"}); second = Resp(200, b"ok")
        session = Session([first, second])
        transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        response = transfer.request("https://host.test/start", "bad")
        self.assertIs(response, second); self.assertTrue(first.closed)
        self.assertEqual(session.urls, ["https://host.test/start", "https://host.test/next"])

    def test_redirect_to_unsupported_scheme_fails(self):
        response = Resp(302, headers={"Location": "file:///tmp/x"})
        session = Session([response]); transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadError): transfer.request("https://h/x", "safe")
        self.assertTrue(response.closed)

    def test_redirect_limit_is_enforced(self):
        responses = [Resp(302, headers={"Location": "/x"}) for _ in range(downloader._MAX_REDIRECTS + 1)]
        session = Session(responses); transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        with self.assertRaisesRegex(downloader.DownloadError, "重定向次数过多"): transfer.request("https://h/x", "bad")
        self.assertEqual(len(session.urls), downloader._MAX_REDIRECTS + 1)

    def test_fetch_rejects_compressed_and_retries_request_error(self):
        session = Session([Resp(headers={"Content-Encoding": "gzip"})])
        transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadError): transfer.fetch("https://h/x", 99, lambda c: b"".join(c), "bad")
        session = Session([downloader.requests.ConnectionError("x"), Resp(body=b"ok")])
        transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        with patch.object(transfer, "wait") as wait:
            self.assertEqual(transfer.fetch("https://h/x", 99, lambda c: b"".join(c), "bad"), b"ok")
        wait.assert_called_once_with(0.5)

    def test_fetch_non_numeric_content_length_is_tolerated(self):
        session = Session([Resp(body=b"ok", headers={"Content-Length": "not-a-number"})])
        transfer = downloader._Transfer(session, None, time.monotonic() + 5)
        self.assertEqual(transfer.fetch("https://h/x", 10, lambda c: b"".join(c), "bad"), b"ok")

    def test_read_guard_without_socket_fails_live_custom_stream(self):
        response = Resp(body=b"x"); response.raw = type("Raw", (), {"_fp": type("FP", (), {"fp": object()})()})()
        transfer = downloader._Transfer(Session([]), None, time.monotonic() + 5)
        with self.assertRaises(downloader.DownloadError):
            with transfer.read_guard(response): pass

    def test_read_guard_empty_response_allows_no_socket(self):
        response = Resp(body=b"x"); transfer = downloader._Transfer(Session([]), None, time.monotonic() + 5)
        with transfer.read_guard(response): pass

    def test_wait_uses_cancel_event(self):
        event = threading.Event(); transfer = downloader._Transfer(Session([]), event, time.monotonic() + 2)
        with patch.object(event, "wait", return_value=True) as waited:
            with self.assertRaises(downloader.DownloadCancelled):
                event.set(); transfer.wait(1)
        waited.assert_not_called()

if __name__ == "__main__": unittest.main()
