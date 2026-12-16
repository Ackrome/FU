"""Автономные проверки HLS на поддельных сетевых ответах."""

import io
import socket
import ssl
import unittest
from unittest.mock import MagicMock, patch

import hls_check as hls


MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=500000\nlow/stream.m3u8\n"
MEDIA = b"#EXTM3U\r\n#EXT-X-TARGETDURATION:6\r\n#EXTINF:5.82,\r\nsegment.ts\r\n"


def reply(body=b"", status=200, location=None):
    headers = f"HTTP/1.1 {status} Test\r\nContent-Length: {len(body)}\r\n"
    if location:
        headers += f"Location: {location}\r\n"
    sock = MagicMock()
    sock.makefile.return_value = io.BytesIO((headers + "\r\n").encode() + body)
    return sock


class HlsTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enterContext(patch.object(socket, "getaddrinfo"))
        self.dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 80))]
        self.connect = self.enterContext(patch.object(socket, "create_connection"))
        self.url = "http://stream.test/live?key=private"

    def test_master_and_media_need_only_one_request_each(self):
        self.connect.side_effect = [reply(MASTER), reply(MEDIA)]
        self.assertTrue(hls.check_hls(self.url))
        self.assertTrue(hls.check_hls(self.url))
        self.assertEqual(self.connect.call_count, 2)
        self.assertEqual(self.connect.call_args.args[0], ("1.1.1.1", 80))

    def test_invalid_or_empty_manifest(self):
        for body in (b"<html>not HLS</html>", b"#EXTM3U\n", b"#EXTM3U\n#EXTINF:-1,One\nhttps://tv.test/",
                     b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\n",
                     b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1000\n<error>\n", MASTER + b"\xff"):
            with self.subTest(body=body):
                self.connect.return_value = reply(body)
                self.assertFalse(hls.check_hls(self.url))

    def test_network_and_http_failures(self):
        for failure in (reply(status=429), reply(status=503), TimeoutError(self.url)):
            self.connect.side_effect = [failure]
            with self.assertRaises(hls.HlsTemporaryError) as raised:
                hls.check_hls(self.url)
            self.assertNotIn("private", str(raised.exception))
        self.connect.side_effect = [reply(status=404)]
        self.assertFalse(hls.check_hls(self.url))

    def test_redirect_is_resolved_without_requesting_child_playlist(self):
        self.connect.side_effect = [reply(status=302, location="/master"), reply(MASTER)]
        self.assertTrue(hls.check_hls(self.url))
        self.assertEqual(self.connect.call_count, 2)

    def test_https_checks_certificate_for_original_hostname(self):
        context = hls._tls_context()
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        with patch.object(context, "wrap_socket", return_value=reply(MASTER)) as wrap:
            self.assertTrue(hls.check_hls("https://cdn.test/master.m3u8"))
        self.assertEqual(wrap.call_args.kwargs["server_hostname"], "cdn.test")
        self.assertEqual(self.connect.call_args.args[0], ("1.1.1.1", 443))

    def test_redirect_limit_and_bounded_read(self):
        self.connect.side_effect = [reply(status=307, location="/next") for _ in range(4)]
        self.assertFalse(hls.check_hls(self.url))
        self.assertEqual(self.connect.call_count, 4)
        self.connect.side_effect = [reply(b"#EXTM3U\n" + b"#comment\n" * 20000 + MASTER[8:])]
        self.assertFalse(hls.check_hls(self.url))

    def test_private_redirect_stops_before_connecting(self):
        self.dns.side_effect = [self.dns.return_value, [(2, 1, 6, "", ("10.0.0.1", 80))]]
        self.connect.side_effect = [reply(status=301, location="http://other.test/live")]
        self.assertFalse(hls.check_hls(self.url))
        self.connect.assert_called_once()

    def test_bad_scheme_credentials_and_private_addresses(self):
        for url in ("file:///x", "http://name:password@stream.test", "https://", "ftp://example.test/"):
            self.assertFalse(hls.check_hls(url))
        for ip in ("127.0.0.1", "192.168.0.1", "169.254.1.1", "::1", "224.1.1.1"):
            self.dns.return_value = [(2, 1, 6, "", (ip, 80))]
            self.assertFalse(hls.check_hls(self.url))
        self.connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
