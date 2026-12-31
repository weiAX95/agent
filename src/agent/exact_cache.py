"""仅供已认证异步聊天使用的短期、进程内精确缓存。"""

import hashlib
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Lock
from typing import NamedTuple

import httpx
from langchain_core.messages import AIMessage

from src.agent.chat_guardrails import GuardrailViolation, check_input, check_output, guardrail_version
from src.agent.physical_transport import active_metered_run
from src.agent.provider_usage import ProviderUsageParser
from src.agent.tool_guard import ToolSession, active_tools
from src.agent.tool_policy import CHAT, permissions_for

logger = logging.getLogger(__name__)
_MAX_ENTRIES = 128
_MAX_ANSWER_BYTES = 32 * 1024
_MAX_REQUEST_BYTES = 256 * 1024
_FIELDS = {
    "model", "messages", "temperature", "top_p", "max_tokens", "max_completion_tokens",
    "stop", "n", "seed", "frequency_penalty", "presence_penalty", "stream",
    "tools", "tool_choice", "parallel_tool_calls",
}


def cache_settings() -> tuple[int, str] | None:
    """零秒关闭。策略、部署或授权的业务语义改变时由运维更新版本号。"""
    raw = os.getenv("GATEWAY_EXACT_CACHE_TTL_SECONDS", "0")
    if not re.fullmatch(r"[0-9]{1,3}", raw) or int(raw) > 300:
        raise ValueError("GATEWAY_EXACT_CACHE_TTL_SECONDS 必须是 0–300 之间的整数")
    if not int(raw):
        return None
    version = os.getenv("GATEWAY_EXACT_CACHE_VERSION", "")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", version):
        raise ValueError("启用精确缓存必须提供有效的 GATEWAY_EXACT_CACHE_VERSION")
    return int(raw), version


class _Policy(NamedTuple):
    ttl: int
    version: str
    guardrails: str
    web_hosts: str


class _Ticket(NamedTuple):
    key: bytes
    epoch: int
    policy: _Policy
    session: ToolSession


@dataclass(slots=True)
class _Turn:
    """同一轮的子任务共享候选。只有最终提交成功的纯文本回答可对其它轮次可见。"""

    calls: int = 0
    closed: bool = False
    candidate: tuple[_Ticket, str] | None = field(default=None, repr=False)
    response: httpx.Response | None = field(default=None, repr=False)


_turn = ContextVar[_Turn | None]("cache_turn", default=None)
_entries: OrderedDict[bytes, tuple[float, str]] = OrderedDict()
_lock = Lock()
_epoch = 0


def begin_cache_turn():
    return _turn.set(_Turn() if cache_settings() else None)


def end_cache_turn(token):
    turn = _turn.get()
    if turn is not None:
        turn.closed = True
        turn.response = None
        turn.candidate = None
    _turn.reset(token)


def clear_exact_cache():
    """同时使清空前的在途候选失效。"""
    global _epoch
    with _lock:
        _entries.clear()
        _epoch += 1


def _safe_scope(session: ToolSession) -> bool:
    return (not session.counts and not session.audit_failed and not session.knowledge_only
            and not session.private_access and not session.web_evidence
            and session.allowed == permissions_for(session.controller.owner_id))


def _policy() -> _Policy | None:
    settings = cache_settings()
    if settings is None:
        return None
    return _Policy(*settings, guardrail_version(), os.getenv("GATEWAY_WEB_ALLOWED_HOSTS", ""))


def publish_cache_turn(answer: str):
    """主事务成功提交后调用。未完成、并发、多次调用或业务层改写答案均不存入。"""
    turn = _turn.get()
    if turn is None or turn.closed or turn.calls != 1 or not turn.candidate:
        return
    ticket, content = turn.candidate
    turn.candidate = None
    if answer != content:
        return
    try:
        if not _safe_scope(ticket.session) or ticket.policy != _policy():
            return
        check_output(content)
    except (GuardrailViolation, ValueError):
        return
    with _lock:
        if _epoch != ticket.epoch:
            return
        now = time.monotonic()
        for stale in [k for k, (expiry, _) in _entries.items() if expiry <= now]:
            del _entries[stale]
        _entries[ticket.key] = (now + ticket.policy.ttl, content)
        _entries.move_to_end(ticket.key)
        if len(_entries) > _MAX_ENTRIES:
            _entries.popitem(last=False)


async def _authorize_hit(session: ToolSession, profile: str):
    """命中不会走物理调用登记，在返回前必须独立复核账号、会话与运行归属。"""
    from sqlalchemy import select

    from api.db import AsyncSessionLocal
    from api.models import AgentRun, ChatMessage, ChatSession, User

    c = session.controller
    async with AsyncSessionLocal() as db:
        valid = await db.scalar(
            select(AgentRun.id)
            .join(ChatSession, ChatSession.id == AgentRun.session_id)
            .join(User, User.id == ChatSession.owner_id)
            .join(ChatMessage, ChatMessage.id == AgentRun.assistant_message_id)
            .where(
                AgentRun.id == c.run_id, AgentRun.request_id == c.request_id,
                AgentRun.owner_id == c.owner_id, AgentRun.session_id == session.session_id,
                AgentRun.run_kind == "chat", AgentRun.status == "running",
                AgentRun.recovery_required.is_(False), ChatSession.owner_id == c.owner_id,
                ChatSession.deleted_at.is_(None), User.is_active.is_(True),
                ChatMessage.session_id == session.session_id, ChatMessage.request_id == c.request_id,
                ChatMessage.model_profile == profile, ChatMessage.status == "streaming",
                ChatMessage.role == "assistant",
            )
        )
        if valid is None:
            raise PermissionError("缓存读取授权已失效")


def _cacheable(payload: dict) -> bool:
    """只有无托管工具、无工具历史、无附件的普通 Chat Completions 可以复用。"""
    if (set(payload) - _FIELDS or payload.get("n", 1) != 1
            or payload.get("tool_choice") not in (None, "auto", "none")):
        return False
    for tool in payload.get("tools", []):
        if (not isinstance(tool, dict) or tool.get("type") != "function"
                or not isinstance(tool.get("function"), dict)
                or tool["function"].get("name") not in CHAT):
            return False
    messages = payload.get("messages")
    if (not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages)
            or messages[-1].get("role") != "user"):
        return False
    for message in messages:
        if (set(message) - {"role", "content", "name"}
                or message.get("role") not in ("user", "system", "assistant", "developer")
                or not isinstance(message.get("content"), str)):
            return False
        check_input(message["content"])
    return True


async def _lookup(model, messages, stop, kwargs, streaming):
    turn = _turn.get()
    run = active_metered_run.get()
    session = active_tools.get()
    if turn is None or turn.closed or session is None or run is None or run.routing is None:
        return None, None
    turn.calls += 1
    policy = _policy()
    if (turn.calls != 1 or policy is None or run.owner_id != session.controller.owner_id
            or run.run_id != session.controller.run_id or run.routing.requested != model._cache_profile
            or not _safe_scope(session) or set(kwargs) - (_FIELDS - {"model", "messages"})):
        return None, None
    run.routing.check_active()
    try:
        payload = model._get_request_payload(messages, stop=stop, **kwargs)
        if not _cacheable(payload):
            return None, None
        # 账号 UUID 是当前租户边界。保留消息顺序、系统时间、完整历史和工具声明。
        # 每个客户端另有独立命名空间，重建或轮换密钥后不会读到旧客户端的结果。
        packed = json.dumps([
            model._cache_namespace, model._cache_profile, model.model_name, policy,
            str(run.owner_id), str(session.session_id), sorted(session.allowed), streaming, payload,
        ], ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (GuardrailViolation, ValueError, TypeError, RecursionError):
        return None, None
    if len(packed) > _MAX_REQUEST_BYTES:
        return None, None
    key = hashlib.sha256(packed).digest()
    with _lock:
        epoch = _epoch
        entry = _entries.get(key)
        if entry and entry[0] <= time.monotonic():
            del _entries[key]
            entry = None
    if entry is None:
        return None, _Ticket(key, epoch, policy, session)
    await _authorize_hit(session, model._cache_profile)
    run.routing.check_active()
    if turn.closed or turn.calls != 1 or not _safe_scope(session) or _policy() != policy:
        raise PermissionError("缓存策略已变更")
    with _lock:
        if _entries.get(key) is not entry or entry[0] <= time.monotonic():
            return None, None
        _entries.move_to_end(key)
    check_output(entry[1])
    run.routing.seal()
    logger.info("gateway_cache run_id=%s status=hit", run.run_id)
    return entry[1], None


async def _observe_stream(response):
    turn = _turn.get()
    if (turn is not None and not turn.closed and turn.calls == 1 and response.status_code == 200
            and response.headers.get("content-type", "").split(";")[0].strip() == "text/event-stream"):
        turn.response = response


def _complete_stream():
    """供应商 stop 之后连接仍可能异常断开，必须另见到完整的 [DONE] 帧。"""
    turn = _turn.get()
    if turn is None or turn.response is None:
        return False
    response, turn.response = turn.response, None
    parser = getattr(response.stream, "parser", None)
    if isinstance(parser, ProviderUsageParser):
        return parser.completed
    try:
        parser = ProviderUsageParser()
        parser.feed(response.content)
        return parser.completed
    except httpx.ResponseNotRead:
        return False


def _plain(message):
    return (isinstance(message, AIMessage) and isinstance(message.content, str)
            and message.additional_kwargs in ({}, {"refusal": None})
            and not message.tool_calls and not message.invalid_tool_calls
            and not getattr(message, "tool_call_chunks", None))


def _stage(ticket, content):
    turn = _turn.get()
    if turn is not None and not turn.closed and turn.calls == 1 and content.strip():
        try:
            check_output(content)
        except GuardrailViolation:
            return
        if len(content.encode()) <= _MAX_ANSWER_BYTES:
            turn.candidate = (ticket, content)


def cached_chat_model(profile, params):
    """直接 astream 绕开 LangChain BaseCache，在模型适配层统一处理两条异步路径。"""
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
    from langchain_openai import ChatOpenAI
    from pydantic import PrivateAttr

    class CachedChatOpenAI(ChatOpenAI):
        _cache_profile: str = PrivateAttr(default=profile)
        _cache_namespace: str = PrivateAttr(default_factory=lambda: uuid.uuid4().hex)

        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            hit, ticket = await _lookup(self, messages, stop, kwargs, False)
            if hit is not None:
                return ChatResult(generations=[ChatGeneration(message=AIMessage(content=hit))])
            result = await super()._agenerate(messages, stop=stop, run_manager=run_manager, **kwargs)
            if (ticket and len(result.generations) == 1
                    and (result.llm_output or {}).get("model_name") == self.model_name):
                generation = result.generations[0]
                if (_plain(generation.message)
                        and (generation.generation_info or {}).get("finish_reason") == "stop"):
                    _stage(ticket, generation.message.content)
            return result

        async def _astream(self, messages, stop=None, run_manager=None, **kwargs):
            hit, ticket = await _lookup(self, messages, stop, kwargs, True)
            if hit is not None:
                # 只合成纯文本，不复用供应商 ID、工具、回执、token 数或原始元数据。
                yield ChatGenerationChunk(message=AIMessageChunk(content=hit))
                return
            parts, size, stopped = [], 0, False
            source = super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
            async with aclosing(source):
                async for chunk in source:
                    if ticket:
                        info = chunk.generation_info or {}
                        reason = info.get("finish_reason")
                        if (not _plain(chunk.message) or reason not in (None, "stop")
                                or (reason and info.get("model_name") != self.model_name)
                                or (stopped and (reason or chunk.message.content))):
                            ticket = None
                        else:
                            stopped = reason == "stop" or stopped
                            size += len(chunk.message.content)
                            if size > _MAX_ANSWER_BYTES:
                                ticket = None
                            elif chunk.message.content:
                                parts.append(chunk.message.content)
                    yield chunk
            if ticket and stopped and _complete_stream():
                _stage(ticket, "".join(parts))

    params["http_async_client"].event_hooks["response"].append(_observe_stream)
    return CachedChatOpenAI(**params, default_headers={"Accept-Encoding": "identity"})
