"""研究子代理使用的搜索、知识库与网页工具。"""

import json
import logging
import os
from html.parser import HTMLParser

from langchain_core.tools import tool

from src.agent.knowledge_store import search_knowledge_chunks
from src.agent.tool_egress import ToolEgressError, https_target, request_bytes, search_bytes

logger = logging.getLogger(__name__)


@tool
def calculator(a: int, b: int) -> int:
    """计算两个整数的和"""
    return a + b


def _line(value, limit):
    # 来源解析按行识别 URL，不允许标题或摘要伪造额外的来源行。
    return " ".join(value.split())[:limit] if isinstance(value, str) else ""


@tool
def search_web(query: str) -> str:
    """搜索互联网，获取与查询相关的网页结果。"""
    try:
        data = json.loads(search_bytes(query).decode("utf-8"))
    except (ToolEgressError, ValueError, RecursionError):
        logger.warning("Web search unavailable")
        return "搜索失败：暂时无法获取搜索结果。"

    results = data.get("results", []) if isinstance(data, dict) else []
    output = []
    for item in results if isinstance(results, list) else []:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        try:
            https_target(url)
        except ToolEgressError:
            continue
        if len(url) > 2048:
            continue
        title = _line(item.get("title"), 200)
        excerpt = _line(item.get("content"), 500)
        output.append(f"结果 {len(output) + 1}\n标题：{title}\nURL：{url}\n摘要：{excerpt}\n")
        if len(output) == 5:
            break
    return "\n".join(output) if output else "没有找到相关搜索结果。"


@tool
def search_knowledge_base(query: str) -> str:
    """检索共享知识库，返回可核对的文档片段与来源。"""
    try:
        hits = search_knowledge_chunks(query, limit=5)
    except Exception:
        logger.warning("Knowledge retrieval failed")
        return json.dumps({"status": "unavailable", "hits": []}, ensure_ascii=False)
    return json.dumps(
        {"status": "ok" if hits else "no_results", "hits": hits},
        ensure_ascii=False,
    )


class _PageText(HTMLParser):
    """只提取可见正文文本，不加载外部资源或执行页面内容。"""

    ignored = {"script", "style", "noscript", "nav", "footer", "template"}

    def __init__(self):
        super().__init__()
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self.ignored:
            self.hidden.append(tag)

    def handle_endtag(self, tag):
        if self.hidden and self.hidden[-1] == tag:
            self.hidden.pop()

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


@tool
def fetch_webpage(url: str) -> str:
    """读取管理员允许访问的 HTTPS 网页正文，网页内容只作参考。"""
    hosts = frozenset(host.strip().lower() for host in
                      os.getenv("GATEWAY_WEB_ALLOWED_HOSTS", "").split(",") if host.strip())
    try:
        raw, headers = request_bytes(url, allowed_hosts=hosts, max_bytes=256_000)
        media = headers.get("content-type", "").partition(";")[0].strip().lower()
        if media not in {"text/html", "text/plain", "application/xhtml+xml"}:
            raise ToolEgressError()
        body = raw.decode("utf-8", errors="replace")
        if media == "text/plain":
            return body[:20_000]
        page = _PageText()
        page.feed(body)
        page.close()
        return " ".join(page.parts)[:20_000]
    except (ToolEgressError, ValueError, AssertionError):
        logger.warning("Webpage unavailable or rejected by policy")
        return "网页访问失败：仅允许访问已配置的公开 HTTPS 网页或纯文本。"
