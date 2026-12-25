import socket
import unittest
from unittest.mock import patch

import downloader


def dns(*addresses):
    return [(socket.AF_INET if ":" not in address else socket.AF_INET6,
             socket.SOCK_STREAM, 6, "", (address, 443) if ":" not in address else (address, 443, 0, 0))
            for address in addresses]


class TransportSecurityTests(unittest.TestCase):
    def test_rejects_private_special_and_mapped_addresses(self):
        for address in (
            "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
            "169.254.1.1", "0.0.0.0", "100.64.0.1", "224.0.0.1",
            "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1",
        ):
            with self.subTest(address=address), patch("downloader.socket.getaddrinfo", return_value=dns(address)):
                with self.assertRaises(downloader.DownloadError):
                    downloader._validated_url(f"https://{f'[{address}]' if ':' in address else address}/x")

    def test_url_rejects_credentials_port_http_and_local_names(self):
        cases = (
            "http://example.test/a", "https://u:p@example.test/a",
            "https://example.test:444/a", "https://example.test:0/a",
            "https://localhost/a", "https://x.localhost/a",
        )
        with patch("downloader.socket.getaddrinfo", return_value=dns("8.8.8.8")):
            for url in cases:
                with self.subTest(url=url), self.assertRaises(downloader.DownloadError):
                    downloader._validated_url(url)

    def test_all_dns_answers_must_be_public(self):
        with patch("downloader.socket.getaddrinfo", return_value=dns("8.8.8.8", "127.0.0.1")):
            with self.assertRaises(downloader.DownloadError):
                downloader._validated_url("https://mixed.example/a")

    def test_connection_uses_pinned_ip_and_preserves_hostname_pool(self):
        with patch("downloader.socket.getaddrinfo", return_value=dns("8.8.8.8")):
            with downloader._pinned_dns("https://origin.example/a") as (host, addresses):
                adapter = downloader._pinned_adapter(host, addresses)
                pool = adapter.get_connection("https://origin.example/a")
                self.assertEqual(pool.host, "origin.example")
                with patch("downloader.socket.create_connection", return_value=object()) as connect:
                    pool.ConnectionCls("origin.example", port=443)._new_conn()
                    self.assertEqual(connect.call_args.args[0], ("8.8.8.8", 443))
                adapter.close()

    def test_resolver_is_never_globally_replaced(self):
        original = socket.getaddrinfo
        with patch("downloader.socket.getaddrinfo", return_value=dns("8.8.8.8")) as resolver:
            with downloader._pinned_dns("https://origin.example/a"):
                self.assertIs(socket.getaddrinfo, resolver)
            self.assertIs(socket.getaddrinfo, resolver)
        self.assertIsNotNone(original)


if __name__ == "__main__":
    unittest.main()
