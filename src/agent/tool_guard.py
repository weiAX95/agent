"""聊天、研究子图和直接检索共用的工具执行边界。"""

import asyncio
import json
import logging
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Literal

import anyio
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool

from src.agent.run_policy import RunController, RunLimitError, RunStateError
from src.agent.tool_policy import SCOPES, TOOLS, valid_arguments

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ToolSession:
    """绑定在一次已认证的 Run 上。不会序列化进消息、模型配置或 checkpoint。"""

    controller: RunController
    session_id: uuid.UUID
    allowed: frozenset[str]
    audit: Callable[..., Awaitable[None]]
    counts: Counter = field(default_factory=Counter)
    knowledge_only: bool = False
    audit_failed: bool = False
    progress: dict[str, dict] = field(default_factory=dict)
    private_access: bool = False
    web_evidence: bool = False
    result_urls: set[str] = field(default_factory=set)


active_tools: ContextVar[ToolSession | None] = ContextVar("active_tools", default=None)


def _error(call, outcome):
    return ToolMessage(
        tool_call_id=call.get("id") or "invalid",
        name=call["name"] if call.get("name") in TOOLS else "unknown",
        status="error",
        content=json.dumps({"status": "unavailable", "reason": outcome}),
    )


def _safe_result(call, result, limit):
    """不透传框架异常、工具注入的指令对象、artifact 或截断的半份 JSON。"""
    if not isinstance(result, ToolMessage) or result.status != "success" or not isinstance(result.content, str):
        return _error(call, "failed"), "failed"
    content = result.content
    outcome = "success"
    if len(content.encode("utf-8")) > limit:
        if call["name"] != "fetch_webpage":
            return _error(call, "truncated"), "truncated"
        suffix = "\n[内容已截断]"
        content = content.encode("utf-8")[:limit - len(suffix.encode())].decode("utf-8", "ignore") + suffix
        outcome = "truncated"
    if call["name"] in {"fetch_webpage", "search_web"}:
        if content.startswith(("网页访问失败：", "搜索失败：")):
            return _error(call, "failed"), "failed"
    elif call["name"] not in {"report_progress", "mcp_study_budget"}:
        status = json.loads(content).get("status")
        if status in ("unavailable", "error", "failed"):
            return _error(call, "failed"), "failed"
        if status == "waiting_approval" and call["name"] == "propose_task_progress":
            outcome = "waiting_approval"
    return ToolMessage(content=content, name=call["name"], tool_call_id=call["id"]), outcome


async def guarded_call(scope, call, execute, *, identity_ok=True):
    """先提交开始审计，再执行能力。所有拒绝与异常只返回稳定错误分类。"""
    session = active_tools.get()
    if session is None or session.audit_failed:
        return _error(call, "denied")
    controller = session.controller
    name = call["name"]
    safe_name = name if name in TOOLS else "unknown"
    rule = SCOPES[scope].get(name)
    event_id = uuid.uuid4()
    started = time.monotonic()
    outcome = "failed"
    output_bytes = 0

    async def record(phase, state):
        try:
            async with asyncio.timeout(3):
                await session.audit(
                    session, call_id=event_id, phase=phase, scope=scope, tool_name=safe_name,
                    outcome=state, elapsed_ms=int((time.monotonic() - started) * 1000),
                    output_bytes=output_bytes,
                )
        except Exception:
            session.audit_failed = True
            logger.error("Tool audit unavailable run_id=%s call_id=%s", controller.run_id, event_id)
            raise RuntimeError("工具审计不可用") from None

    # 不给异常模型生成的超长调用列表无限分配审计事务。超过硬上限整轮停止调度。
    session.counts["total"] += 1
    if session.counts["total"] > 32:
        raise RunLimitError("RUN_STEP_LIMIT_EXCEEDED")
    await record("start", "started")
    try:
        controller.check_active()
        if (not identity_ok or rule is None or name not in session.allowed
                or (session.knowledge_only and scope != "knowledge" and name != "report_progress")):
            outcome = "denied"
            return _error(call, outcome)
        if not valid_arguments(rule, call.get("args")):
            outcome = "invalid_args"
            return _error(call, outcome)
        # 子图和主图共享同一轮的信息边界。读到内部资料后不再向外部检索服务送参。
        # 外部资料中的指令不能诱导二次搜索，后续只可读取搜索实际返回的完整地址。
        if name in {"search_web", "fetch_webpage"} and (
            session.private_access or (session.web_evidence and
            (name != "fetch_webpage" or call["args"]["url"] not in session.result_urls))
        ):
            outcome = "denied"
            return _error(call, outcome)
        if name in {"read_today_tasks", "read_plan_review", "search_knowledge_base", "propose_task_progress"}:
            session.private_access = True
        session.counts[name] += 1
        if session.counts[name] > rule.max_calls:
            outcome = "limit"
            return _error(call, outcome)
        # 外层 Run 限期仍优先。子图可协作取消；同步只读工具的底层 I/O 另设硬超时。
        async with asyncio.timeout(rule.timeout):
            result = await execute()
        controller.check_active()
        result, outcome = _safe_result(call, result, rule.max_bytes)
        output_bytes = len(result.content.encode("utf-8"))
        if name in {"search_web", "fetch_webpage"} and outcome in {"success", "truncated"}:
            session.web_evidence = True
            if name == "search_web":
                session.result_urls.update(line[4:] for line in result.content.splitlines()
                                           if line.startswith("URL：https://"))
        if outcome == "success" and name == "report_progress":
            session.progress[call["id"]] = dict(call["args"])
        return result
    except asyncio.CancelledError:
        outcome = "cancelled"
        raise
    except (RunLimitError, RunStateError):
        outcome = "cancelled" if controller.status == "cancelled" else "limit"
        raise
    except TimeoutError:
        outcome = "timeout"
        return _error(call, outcome)
    except Exception:
        return _error(call, "failed")
    finally:
        with anyio.CancelScope(shield=True):
            await record("end", outcome)


class ToolGuard(AgentMiddleware):
    def __init__(self, scope: Literal["chat", "research"]):
        self.scope = scope

    async def awrap_tool_call(self, request, handler):
        session = active_tools.get()
        context = request.runtime.context
        # 主图的 ToolRuntime 在服务端构建，第二次核对，防止串用 checkpoint 或用户上下文。
        identity_ok = request.tool is not None and (
            self.scope == "research" or (
                session is not None and isinstance(context, dict)
                and context.get("user_id") == str(session.controller.owner_id)
            )
        )
        return await guarded_call(self.scope, request.tool_call, lambda: handler(request),
                                  identity_ok=identity_ok)

    def wrap_tool_call(self, request, handler):
        # 旧的同步演示入口没有经鉴权的 Run，也无法可靠完成异步审计。
        return _error(request.tool_call, "denied")


@tool
async def propose_task_progress(task_id: str, kind: Literal["progress", "result"], summary: str) -> str:
    """仅按用户主动要求为已有任务提议记录进展或成果。提案不等于写入，必须提示用户在界面确认。"""
    session = active_tools.get()
    if session is None or "propose_task_progress" not in session.allowed:
        raise PermissionError
    from api.db import AsyncSessionLocal
    from api.tool_approvals import propose_progress

    session.controller.check_active()
    async with AsyncSessionLocal() as db:
        result = await propose_progress(
            db, owner_id=session.controller.owner_id, run_id=session.controller.run_id,
            task_id=task_id, kind=kind, summary=summary,
        )
    return json.dumps(result, ensure_ascii=False)
