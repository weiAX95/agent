"""聊天明文的输入输出策略。检测用的折叠文本不会替换用户实际看到的内容。"""

import hashlib
import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache


MAX_OUTPUT_CHARS = 131_072
_MAX_TERM_CHARS = 128
# 内置检测只需看到凭据的起始部分。最长的 Bearer 判定只需 6 + 32 + 12 个字符。
# 扩展内置规则时要同步核对前瞻长度和缓存版本。
_LOOKAHEAD = 64
_RULE_VERSION = "chat-guardrails-v1"
_INVALID = re.compile(r"[\x00\ud800-\udfff]")
_MARKERS = {
    "sk-": r"[a-z0-9_-]{16}",
    "github_pat_": r"[a-z0-9_]{16}",
    **{f"gh{kind}_": r"[a-z0-9]{16}" for kind in "pousr"},
    "akia": r"[a-z0-9]{16}",
    "asia": r"[a-z0-9]{16}",
    # 超长分隔符也拒绝，防止借无限空白拖住流或越过检测窗口。
    "bearer": r"(?:[ \t]{1,32}[a-z0-9._~+/-]{12}|[ \t]{33})",
}
_CREDENTIAL = re.compile("|".join(re.escape(head) + tail for head, tail in _MARKERS.items()))
_PEM_START = "-----begin "
_PRIVATE_KEY = re.compile(_PEM_START + r"(?:[a-z0-9-]{1,24} )?private key-----")
_START = re.compile("|".join(map(re.escape, (*_MARKERS, _PEM_START))))


class GuardrailViolation(Exception):
    """异常和审计只携带固定分类，不能携带命中的文本或配置。"""

    def __init__(self, code: str, reason: str):
        self.code = code
        self.reason = reason
        super().__init__(code, reason)


@dataclass(frozen=True, slots=True)
class _Policy:
    mode: str
    terms: tuple[str, ...]
    prefixes: frozenset[str]
    longest_prefix: int
    version: str


@lru_cache(maxsize=4)
def _compile(mode: str, raw: str) -> _Policy:
    if mode not in {"stream", "buffer"}:
        raise ValueError("GATEWAY_GUARDRAIL_MODE 必须为 stream 或 buffer")
    try:
        if len(raw) > 131_072:
            raise ValueError
        values = json.loads(raw)
        if (not isinstance(values, list) or len(values) > 64
                or any(not isinstance(v, str) or not v.strip() or _INVALID.search(v)
                       or len(v.casefold()) > _MAX_TERM_CHARS for v in values)):
            raise ValueError
    except (ValueError, RecursionError):
        raise ValueError("GATEWAY_GUARDRAIL_DENY_JSON 必须是最多 64 项的非空短语数组") from None

    terms = tuple(sorted({v.casefold() for v in values}))
    prefixes = frozenset(word[:n] for word in (*_MARKERS, _PEM_START, *terms)
                         for n in range(1, len(word)))
    snapshot = json.dumps([_RULE_VERSION, mode, terms], ensure_ascii=True).encode("ascii")
    return _Policy(mode, terms, prefixes, max(map(len, prefixes)), hashlib.sha256(snapshot).hexdigest())


def _policy() -> _Policy:
    return _compile(os.getenv("GATEWAY_GUARDRAIL_MODE", "stream"),
                    os.getenv("GATEWAY_GUARDRAIL_DENY_JSON", "[]"))


def validate_guardrails() -> None:
    """启动阶段就拒绝错误设置，避免请求首包发出后才发现配置无效。"""
    _policy()


def guardrail_version() -> str:
    """使用规范化后的策略指纹隔离缓存，禁止把策略原文写进键或日志。"""
    return _policy().version


def _scan(text: str, policy: _Policy, code: str) -> str:
    if not isinstance(text, str) or _INVALID.search(text):
        raise GuardrailViolation(code, "invalid_text")
    folded = text.casefold()
    if _PRIVATE_KEY.search(folded):
        raise GuardrailViolation(code, "private_key")
    if _CREDENTIAL.search(folded):
        raise GuardrailViolation(code, "credential")
    if any(term in folded for term in policy.terms):
        raise GuardrailViolation(code, "policy")
    return folded


def check_input(text: str) -> None:
    """入口已限制消息长度。此处与输出共用凭据和字面短语策略。"""
    _scan(text, _policy(), "CHAT_INPUT_BLOCKED")


def check_output(text: str) -> None:
    """对最终答案单独检查。模型最终文本可能与逐块输出的拼接不同。"""
    if isinstance(text, str) and len(text) > MAX_OUTPUT_CHARS:
        raise GuardrailViolation("CHAT_OUTPUT_BLOCKED", "output_limit")
    _scan(text, _policy(), "CHAT_OUTPUT_BLOCKED")


def _retained(folded: str, policy: _Policy) -> int:
    """找最早仍可能与后续片段构成禁用内容的位置，普通中文不引入固定延迟。"""
    marker = _START.search(folded, max(0, len(folded) - _LOOKAHEAD + 1))
    keep = len(folded) - marker.start() if marker else 0
    # 完整的凭据前缀与未完成的业务短语可能重叠，保留更长的一段。
    for n in range(min(len(folded), policy.longest_prefix), keep, -1):
        if folded[-n:] in policy.prefixes:
            return n
    return keep


class OutputGuard:
    """每轮持有独立策略快照。流式只释放安全前缀，全缓冲在成功结束前不释放。"""

    def __init__(self):
        self._policy = _policy()
        self._length = 0
        self._pending = ""
        self._parts: list[str] = []
        self._closed = False

    def feed(self, chunk: str) -> str:
        if self._closed:
            raise RuntimeError("输出检查已结束")
        try:
            if not isinstance(chunk, str):
                raise GuardrailViolation("CHAT_OUTPUT_BLOCKED", "invalid_text")
            self._length += len(chunk)
            if self._length > MAX_OUTPUT_CHARS:
                raise GuardrailViolation("CHAT_OUTPUT_BLOCKED", "output_limit")
            current = self._pending + chunk
            folded = _scan(current, self._policy, "CHAT_OUTPUT_BLOCKED")
        except GuardrailViolation:
            self._pending = ""
            self._parts.clear()
            self._closed = True
            raise
        # casefold 可能将一个字符展开成多个字符。按原文保守多留，避免切开展开字符。
        keep = _retained(folded, self._policy)
        boundary = max(0, len(current) - keep)
        safe, self._pending = current[:boundary], current[boundary:]
        if self._policy.mode == "buffer":
            if safe:
                self._parts.append(safe)
            return ""
        return safe

    def finish(self) -> str:
        """仅正常结束时释放未命中的尾部。失败或重复调用都不能取出缓存的原文。"""
        if self._closed:
            return ""
        self._closed = True
        self._parts.append(self._pending)
        result = "".join(self._parts)
        self._parts.clear()
        self._pending = ""
        return result
