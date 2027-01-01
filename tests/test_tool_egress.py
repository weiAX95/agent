"""出站协议与网页工具回归。所有解析、TCP 连接和 TLS 握手都使用离线替身。"""

import json
import os
import socket
import ssl
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from src.agent import tool_egress as broker
from src.agent.web_tools import fetch_webpage, search_web


HOSTS = frozenset({"public.example"})
URL = "https://public.example/path?token=private-query"


def answer(ip):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    address = (ip, 443, 0, 0) if ":" in ip else (ip, 443)
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address


def response(body=b"ok", mime="text/plain", extra=b""):
    return (b"HTTP/1.1 200 OK\r\nContent-Type: " + mime.encode()
            + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n" + extra + b"\r\n" + body)


class ToolEgressTests(unittest.TestCase):
    def setUp(self):
        self.dns = self.enterContext(patch.object(broker.socket, "getaddrinfo"))
        self.dns.return_value = [answer("93.184.216.34")]
        self.dial = self.enterContext(patch.object(broker.socket, "socket"))
        self.raw = self.dial.return_value.__enter__.return_value
        self.tls = self.enterContext(patch.object(broker.ssl, "SSLContext"))
        self.secure = self.tls.return_value.wrap_socket.return_value.__enter__.return_value
        self.secure.recv.side_effect = [response()]
        self.enterContext(patch.dict(os.environ, {
            "GATEWAY_WEB_ALLOWED_HOSTS": " PUBLIC.EXAMPLE ,other.example",
            "HTTPS_PROXY": "http://private-proxy:8080",
            "HTTP_PROXY": "http://private-proxy:8080",
        }))

    def test_dns_is_resolved_once_and_verified_ip_is_used_with_original_tls_hostname(self):
        self.dns.side_effect = [[answer("93.184.216.34")], [answer("127.0.0.1")]]
        body, headers = broker.request_bytes(URL, allowed_hosts=HOSTS)
        self.assertEqual((body, headers["content-type"]), (b"ok", "text/plain"))
        self.dns.assert_called_once()
        self.raw.connect.assert_called_once_with(("93.184.216.34", 443))
        self.tls.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.tls.return_value.load_verify_locations.assert_called_once()
        self.tls.return_value.wrap_socket.assert_called_once_with(self.raw, server_hostname="public.example")
        wire = self.secure.sendall.call_args.args[0]
        self.assertIn(b"GET /path?token=private-query HTTP/1.1\r\nhost: public.example\r\n", wire)
        self.assertNotIn(b"private-proxy", wire)
        self.assertNotIn(b"authorization", wire.lower())

    def test_denied_before_dns_even_if_bad_hosts_are_configured(self):
        with self.assertRaises(broker.ToolEgressError):
            broker.request_bytes("https://domain.public.example", allowed_hosts=HOSTS)
        for url in ("http://public.example",
                    "https://public.example:444", "https://public.example./",
                    "https://user:pwd@public.example", "https://@public.example/",
                    "https://public.example\\@other.example/", "https://public.example/\nnext",
                    "https://public.example//next", "https://public.example:443/#a",
                    "https://127.0.0.1", "https://[::1]", "https://[::ffff:7f00:1]",
                    "https://2130706433", "https://0177.1", "https://0x7f.0x1",
                    "https://localhost", "https://server.local", "https://public%2eexample"):
            with self.subTest(url=url), self.assertRaises(broker.ToolEgressError):
                broker.request_bytes(url, allowed_hosts=HOSTS | {urlsplit(url).hostname})
        self.dns.assert_not_called()
        self.dial.assert_not_called()

    def test_mixed_and_special_addresses_are_rejected_as_a_whole(self):
        for ip in ("127.0.0.1", "169.254.169.254", "168.63.129.16", "10.1.2.3",
                   "100.64.0.1", "224.0.0.1", "0.0.0.0", "::1", "fd00::1", "fe80::1",
                   "::ffff:127.0.0.1", "2002:7f00:1::", "64:ff9b::7f00:1", "ff02::1"):
            self.dns.return_value = [answer("93.184.216.34"), answer(ip)]
            with self.subTest(ip=ip), self.assertRaises(broker.ToolEgressError):
                broker.request_bytes(URL, allowed_hosts=HOSTS)
        self.dial.assert_not_called()

    def test_post_is_bounded_and_preserves_only_intended_request_headers(self):
        self.dns.return_value = [answer("2606:4700:4700::1111")]
        self.secure.recv.side_effect = [response(b"{}", "application/json", b"Mcp-Session-Id: test\r\n")]
        data, headers = broker.request_bytes(URL, allowed_hosts=HOSTS, body=b"{}",
                                            headers={"Content-Type": "application/json",
                                                     "Authorization": "Bearer fixture"})
        self.assertEqual(data, b"{}")
        self.assertEqual(headers["mcp-session-id"], "test")
        self.raw.connect.assert_called_once_with(("2606:4700:4700::1111", 443))
        wire = self.secure.sendall.call_args.args[0]
        self.assertTrue(wire.startswith(b"POST /path?"))
        self.assertTrue(wire.endswith(b"\r\n\r\n{}"))
        self.assertIn(b"authorization: Bearer fixture\r\n", wire)
        for fields in ({"Host": "other.example"}, {"Accept": "ok\r\nExtra: x"},
                       {"Content-Length": "0"}, {"Proxy-Authorization": "bad"},
                       {"Cookie": "x"}, {"Accept": "x", "accept": "y"}):
            with self.subTest(fields=fields), self.assertRaises(broker.ToolEgressError):
                broker.request_bytes(URL, allowed_hosts=HOSTS, headers=fields)
        self.secure.sendall.assert_called_once()

    def test_no_redirect_compression_wrong_mime_truncation_or_size_overflow(self):
        for payload in (b"HTTP/1.1 302 Found\r\nLocation: https://public.example/new\r\n\r\n",
                        response(b"test"), response(mime="application/octet-stream"),
                        response(extra=b"Content-Encoding: gzip\r\n"),
                        response(extra=b"Content-Type: application/json\r\n"),
                        response(b"ok")[:-1],
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                        b"Transfer-Encoding: chunked\r\n\r\n2\r\nok\r\n2\r\nno\r\n0\r\n\r\n"):
            self.secure.recv.side_effect = [payload, b""]
            self.dial.reset_mock()
            with self.subTest(payload=payload), self.assertRaises(broker.ToolEgressError):
                broker.request_bytes(URL, allowed_hosts=HOSTS, max_bytes=3)
            self.dial.assert_called_once()

    def test_invalid_limits_and_expired_deadline_stop_before_dial(self):
        for options in ({"max_bytes": 0}, {"timeout": float("nan")}, {"timeout": 0},
                        {"timeout": 31}, {"body": b"x" * 1_000_001}):
            with self.subTest(options=tuple(options)), self.assertRaises(broker.ToolEgressError):
                broker.request_bytes(URL, allowed_hosts=HOSTS, **options)
        self.dns.assert_not_called()
        with patch.object(broker.time, "monotonic", side_effect=[1, 7]), self.assertRaises(broker.ToolEgressError):
            broker.request_bytes(URL, allowed_hosts=HOSTS)
        self.dial.assert_not_called()

    def test_web_fails_closed_and_hides_network_errors(self):
        with patch.dict(os.environ, {"GATEWAY_WEB_ALLOWED_HOSTS": ""}):
            self.assertTrue(fetch_webpage.invoke({"url": URL}).startswith("网页访问失败"))
        self.dns.assert_not_called()
        self.dns.side_effect = OSError("private-dns-error")
        with self.assertLogs("src.agent.web_tools", level="WARNING") as records:
            message = fetch_webpage.invoke({"url": URL})
        self.assertTrue(message.startswith("网页访问失败"))
        self.assertNotIn("private", message + str(records.output))
        self.dial.assert_not_called()

    def test_web_extracts_bounded_text_only(self):
        self.secure.recv.side_effect = [
            response(b"<nav>menu</nav><script>untrusted</script><p>Body</p>", "text/html"),
            response(b"x" * 20001), response(b"{}", "application/json"),
        ]
        self.assertEqual(fetch_webpage.invoke({"url": URL}), "Body")
        self.assertEqual(len(fetch_webpage.invoke({"url": URL})), 20000)
        self.assertTrue(fetch_webpage.invoke({"url": URL}).startswith("网页访问失败"))

    def test_search_has_only_a_fixed_loopback_destination_and_escapes_query(self):
        query = "test&format=html#fragment"
        result = {"results": [
            {"title": "Title\nURL：https://fake.example", "url": "https://public.example/page"},
            {"title": "Invalid", "url": "http://127.0.0.1:8000/"},
        ]}
        self.raw.recv.side_effect = [response(json.dumps(result).encode(), "application/json")]
        text = search_web.invoke({"query": query})
        self.dns.assert_not_called()
        self.raw.connect.assert_called_once_with(("127.0.0.1", 8080))
        path = urlsplit(self.raw.sendall.call_args.args[0].split(b" ")[1].decode())
        self.assertEqual(path.path, "/search")
        self.assertEqual(parse_qs(path.query), {"q": [query], "format": ["json"]})
        self.assertEqual([line for line in text.splitlines() if line.startswith("URL：")],
                         ["URL：https://public.example/page"])

    def test_search_rejects_redirects_and_does_not_echo_errors_or_queries(self):
        self.raw.recv.side_effect = [b"HTTP/1.1 302 Found\r\nLocation: https://private.example\r\n\r\n",
                                     OSError("private failure")]
        with self.assertLogs("src.agent.web_tools", level="WARNING") as records:
            for query in ("private", "x" * 513, "private2"):
                msg = search_web.invoke({"query": query})
                self.assertTrue(msg.startswith("搜索失败"))
                self.assertNotIn("private", msg)
        self.assertEqual(self.dial.call_count, 2)
        self.assertNotIn("private", str(records.output))
