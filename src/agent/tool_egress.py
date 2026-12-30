"""工具出站请求。仅连接已校验的数字地址，TLS 仍校验原域名。"""

import ipaddress
import math
import re
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore
from urllib.parse import urlencode, urlsplit

import certifi
import h11

_DNS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tool-dns")
_SLOTS = BoundedSemaphore(8)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_HEADERS = {"accept", "content-type", "authorization", "mcp-protocol-version", "mcp-session-id"}
_MEDIA = {"application/json", "text/event-stream", "text/html", "application/xhtml+xml", "text/plain"}


class ToolEgressError(RuntimeError):
    """错误只携带固定提示，不能回显网址、查询、凭据或上游响应。"""

    def __init__(self):
        super().__init__("工具出站请求被拒绝或未完成")


def https_target(url: str) -> tuple[str, str]:
    """只接受无歧义的 ASCII 域名和源站路径，排除各种数字 IP 写法。"""
    if (not isinstance(url, str) or not 1 <= len(url) <= 4096 or not url.isascii()
            or not url.isprintable() or any(c in url for c in (" ", "\\", "#"))):
        raise ToolEgressError()
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        raise ToolEgressError() from None
    labels = host.split(".")
    if (parts.scheme != "https" or parts.netloc.lower() not in {host, host + ":443"}
            or len(host) > 253 or len(labels) < 2
            or not all(_LABEL.fullmatch(label) for label in labels)
            or not labels[-1][0].isalpha() or labels[-1] in {"localhost", "local", "internal"}
            or parts.path.startswith("//")):
        raise ToolEgressError()
    target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    return host, target


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise ToolEgressError()
    return seconds


def _resolve(host, deadline):
    # getaddrinfo 没有独立超时。调用方按总期限退出，未返回的查询仍占用有限名额。
    if not _SLOTS.acquire(blocking=False):
        raise ToolEgressError()
    try:
        future = _DNS.submit(socket.getaddrinfo, host + ".", 443, type=socket.SOCK_STREAM,
                             proto=socket.IPPROTO_TCP)
    except Exception:
        _SLOTS.release()
        raise
    future.add_done_callback(lambda _: _SLOTS.release())
    records = future.result(timeout=_remaining(deadline))
    if not records:
        raise ToolEgressError()
    # 混合公网和内网的解析整体拒绝。拒绝组播、作用域及 IPv6 转换/隧道地址。
    for family, _, _, _, address in records:
        ip = ipaddress.ip_address(address[0])
        if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_loopback
                or ip.is_link_local or ip.is_unspecified
                or ip == ipaddress.ip_address("168.63.129.16")
                or (ip.version == 4 and family != socket.AF_INET)
                or (ip.version == 6 and (
                    family != socket.AF_INET6 or ip.scope_id or ip.ipv4_mapped or ip.sixtofour
                    or ip.teredo or ip.is_site_local or address[3]
                    or ip not in ipaddress.ip_network("2000::/3")
                    or ip in ipaddress.ip_network("2001::/23")
                    or ip in ipaddress.ip_network("3fff::/20")))):
            raise ToolEgressError()
    return records[0][0], records[0][4][0]


def _response(sock, conn, limit, deadline):
    body = bytearray()
    headers = {}
    while True:
        event = conn.next_event()
        if event is h11.NEED_DATA:
            sock.settimeout(_remaining(deadline))
            conn.receive_data(sock.recv(8192))
        elif isinstance(event, h11.Response):
            if not 200 <= event.status_code < 300:
                raise ToolEgressError()
            for name, value in event.headers:
                key = name.decode("ascii").lower()
                if key in {"content-type", "content-encoding", "mcp-session-id"} and key in headers:
                    raise ToolEgressError()
                headers[key] = value.decode("latin-1")
            media = headers.get("content-type", "").partition(";")[0].strip().lower()
            if (headers.get("content-encoding", "identity").lower() != "identity"
                    or int(headers.get("content-length", "0")) > limit
                    or (media not in _MEDIA and not (event.status_code in {202, 204} and not media))):
                raise ToolEgressError()
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > limit or not headers.get("content-type"):
                raise ToolEgressError()
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            _remaining(deadline)
            return bytes(body), headers
        else:
            raise ToolEgressError()


def _exchange(sock, host, target, body, headers, limit, deadline):
    conn = h11.Connection(h11.CLIENT, max_incomplete_event_size=16_384)
    fields = {"host": host, "accept-encoding": "identity", "connection": "close"}
    for name, value in (headers or {}).items():
        key = name.lower()
        if (key not in _HEADERS or key in fields or not value.isascii()
                or not value.isprintable() or len(value) > 4096):
            raise ToolEgressError()
        fields[key] = value
    if body is not None:
        fields["content-length"] = str(len(body))
    request = h11.Request(method="GET" if body is None else "POST", target=target, headers=list(fields.items()))
    wire = conn.send(request)
    if body:
        wire += conn.send(h11.Data(data=body))
    wire += conn.send(h11.EndOfMessage())
    sock.settimeout(_remaining(deadline))
    sock.sendall(wire)
    return _response(sock, conn, limit, deadline)


def request_bytes(url: str, *, allowed_hosts: frozenset[str], body: bytes | None = None,
                  headers: dict[str, str] | None = None, max_bytes: int = 65536,
                  timeout: float = 5.0) -> tuple[bytes, dict[str, str]]:
    """网页和 MCP 共用。只允许配置内的 HTTPS 主机，禁止代理、自动重试和重定向。"""
    try:
        host, target = https_target(url)
        if (not isinstance(allowed_hosts, frozenset) or host not in allowed_hosts
                or type(max_bytes) is not int or not 1 <= max_bytes <= 1_000_000
                or not math.isfinite(timeout) or not 0 < timeout <= 30
                or (body is not None and (not isinstance(body, bytes) or len(body) > 1_000_000))):
            raise ToolEgressError()
        deadline = time.monotonic() + timeout
        family, ip = _resolve(host, deadline)
        # 显式使用 CA 和数字 IP，不从环境加载代理、netrc、证书替换或 TLS 密钥日志。
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=certifi.where())
        with socket.socket(family, socket.SOCK_STREAM) as raw:
            raw.settimeout(_remaining(deadline))
            raw.connect((ip, 443))
            raw.settimeout(_remaining(deadline))
            with context.wrap_socket(raw, server_hostname=host) as secure:
                return _exchange(secure, host, target, body, headers, max_bytes, deadline)
    except Exception:
        raise ToolEgressError() from None


def search_bytes(query: str) -> bytes:
    """现有 SearXNG 是唯一回环例外。协议、地址和路径固定，只编码查询参数。"""
    try:
        if not query.strip() or len(query) > 512 or not query.isprintable():
            raise ToolEgressError()
        target = "/search?" + urlencode({"q": query, "format": "json"})
        deadline = time.monotonic() + 5
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(_remaining(deadline))
            sock.connect(("127.0.0.1", 8080))
            body, headers = _exchange(sock, "127.0.0.1:8080", target, None,
                                      {"accept": "application/json"}, 262144, deadline)
        if headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            raise ToolEgressError()
        return body
    except Exception:
        raise ToolEgressError() from None
