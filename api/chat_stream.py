"""SSE transport: persistence is completed by the producer before terminal events."""

import asyncio
import json
import logging
import time
import uuid

import anyio
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.responses import StreamingResponse

from api.chat_storage import ChatTurn
from api.tool_audit import append_tool_event
from src.agent.tool_guard import ToolSession, active_tools
from src.agent.tool_policy import permissions_for
from api.gateway_errors import GATEWAY_ERROR_MESSAGES
from src.agent.model_gateway import MODEL_ERROR_MESSAGES, classify_model_error
from src.agent.model_routing import RunRoute
from src.agent.llm import active_model_profile
from src.agent.physical_transport import MeteredRun, active_metered_run
from src.agent.run_policy import RunLimitError

logger = logging.getLogger(__name__)

class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: uuid.UUID
    request_id: uuid.UUID
    model_profile: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_-]{0,31}$")
    message: str = Field(min_length=1, max_length=32000)

    @field_validator("message")
    @classmethod
    def nonempty_message(cls, value):
        if not value.strip():
            raise ValueError("消息不能为空")
        return value


def encode_event(name: str, payload: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def terminal_event(turn: ChatTurn):
    message = turn.assistant
    ids = {"session_id": str(turn.session_id), "request_id": str(turn.request_id),
           "message_id": str(turn.assistant_id), "replayed": turn.replayed}
    if message.status in {"completed", "stopped"}:
        name = "done" if message.status == "completed" else "stopped"
        answer = message.content + ("\n\n[本轮已停止生成]" if name == "stopped" else "")
        return name, {**ids, "answer": answer, "chat_log_id": str(turn.log_id),
                      "memory_status": message.memory_status or "unknown"}
    return "error", {**ids, "code": message.error_code,
                     "message": GATEWAY_ERROR_MESSAGES.get(
                         message.error_code, MODEL_ERROR_MESSAGES.get(
                             message.error_code,
                             "上次请求未完成，请使用新请求重试；异常中断的会话需要先核对上下文",
                         ),
                     )}


def persisted_chat_response(turn, agent, chat_stream, usage_payload,
                            model_profile=None, trace_id=None, run_admission=None):
    async def replay():
        name, payload = terminal_event(turn)
        yield encode_event(name, payload)

    async def stream():
        queue = asyncio.Queue()
        usage = UsageMetadataCallbackHandler()
        partial = ""
        last_saved = time.monotonic()
        started_at = last_saved
        first_token_at = None
        controller = None
        routing = None

        async def on_token(token):
            nonlocal partial, last_saved, first_token_at
            if controller is not None:
                controller.check_active()
            if routing is not None:
                routing.seal()
            if first_token_at is None:
                first_token_at = time.monotonic()
            partial += token
            await queue.put(("token", {"content": token}))
            # One producer owns the DB session. Do not write on every token.
            if time.monotonic() - last_saved >= 1:
                await turn.save_partial(partial)
                last_saved = time.monotonic()

        async def on_activity(agent_name, status, details=None):
            if controller is not None:
                controller.check_active()
            if agent_name in {"read_today_tasks", "read_plan_review"} and status in {"started", "completed", "failed"}:
                label = "计划复盘" if agent_name == "read_plan_review" else "今日任务"
                summary = f"正在读取{label}事实"
                if status == "failed":
                    summary = f"{label}读取未完成"
                elif status == "completed":
                    result_status = details.get("status") if isinstance(details, dict) else None
                    summary = {
                        "no_plan": "没有进行中的计划",
                        "needs_selection": "已找到多个计划，请选择后继续",
                        "not_found": "当前用户没有可读取的指定计划",
                    }.get(result_status, f"{label}事实已读取")
                    data = details.get("data") if isinstance(details, dict) else None
                    counts = data.get("counts") if isinstance(data, dict) else None
                    if result_status == "ok" and isinstance(counts, dict) and all(
                        type(counts.get(key)) is int and counts[key] >= 0
                        for key in ("todo", "in_progress", "done")
                    ):
                        summary += (f"：待办 {counts['todo']} 项、进行中 {counts['in_progress']} 项、"
                                    f"已完成 {counts['done']} 项；成果仅为用户记录")
                event = await turn.append_event("answer", status, summary)
                await queue.put(("agent_step", event))
                return
            if agent_name == "progress" and status == "started" and isinstance(details, dict):
                summary = details.get("summary")
                if isinstance(summary, str) and summary.strip():
                    event = await turn.append_event("answer", "started", summary.strip()[:240])
                    await queue.put(("agent_step", event))
                return
            if agent_name != "research" or status not in {"started", "completed", "failed"}:
                return
            summaries = {"started": "开始查找资料", "completed": "资料检索已完成", "failed": "资料检索失败"}
            if status == "failed" and isinstance(details, dict) and details.get("reason") == "limited":
                summaries["failed"] = "检索未完成，正在整理已获得的信息"
            if status == "completed" and isinstance(details, dict) and details.get("reason") == "no_results":
                summaries["completed"] = "未找到可核对的资料"
            sources = details.get("sources", []) if isinstance(details, dict) else []
            event = await turn.append_event("research", status, summaries[status], sources)
            await queue.put(("agent_step", event))

        async def record_failure(code, content, interrupted=False):
            event = await turn.append_event("answer", "stopped" if interrupted else "failed",
                                            "生成异常中断" if interrupted else "回答生成失败")
            await queue.put(("agent_step", event))
            await turn.finish("interrupted" if interrupted else "failed", content, code)
            logger.info(
                "chat_gateway request_id=%s status=%s code=%s duration_ms=%d first_token_ms=%s",
                turn.request_id, "interrupted" if interrupted else "failed", code,
                int((time.monotonic() - started_at) * 1000),
                int((first_token_at - started_at) * 1000) if first_token_at else "missing",
            )

        async def produce():
            nonlocal controller, routing
            profile_token = active_model_profile.set(model_profile)
            metering_token = None
            deadline_scope = None
            admitted = False

            async def finalize_admission():
                nonlocal admitted
                if not admitted:
                    return
                with anyio.CancelScope(shield=True):
                    try:
                        await run_admission.after_execution(
                            turn.db, turn.run_id, turn.owner_id,
                        )
                    except Exception:
                        logger.exception("Gateway finalization failed; run_id=%s", turn.run_id)
                admitted = False

            try:
                try:
                    controller = await turn.start_run()
                    if run_admission is not None:
                        # Run 已提交、模型尚未发送；Redis 准入和预算预留先在此完成。
                        await run_admission.admit(
                            turn.db, turn.run_id, turn.owner_id,
                            controller.limits.timeout_seconds,
                        )
                        admitted = True
                    # 所有同步 Memory 与异步 Agent 请求继承同一 Run 身份。
                    routing = RunRoute(model_profile, controller.check_active) if model_profile else None
                    metering_token = active_metered_run.set(MeteredRun(
                        turn.run_id, turn.owner_id, trace_id, routing,
                    ))

                    async def on_step():
                        # 主图和研究子图共用步数；数据库 CAS 保存每次已完成的调度。
                        step = controller.record_step()
                        await turn.record_step(step)

                    deadline_scope = asyncio.timeout(controller.limits.timeout_seconds)
                    # 只从已鉴权、已持久化的 Run 颁发权限，工具参数和历史消息不能更改归属。
                    tools = ToolSession(controller, turn.session_id, permissions_for(turn.owner_id),
                                        append_tool_event)
                    tools_token = active_tools.set(tools)
                    try:
                        async with deadline_scope:
                            result = await chat_stream(
                                message=turn.user_content, user_id=str(turn.owner_id),
                                session_id=str(turn.session_id), agent=agent,
                                on_token=on_token, callbacks=[usage], on_activity=on_activity,
                                run_controller=controller, on_step=on_step,
                            )
                            if tools.audit_failed:
                                raise RuntimeError("工具审计失败")
                    finally:
                        active_tools.reset(tools_token)
                    controller.check_active()
                    status, answer = result[:2]
                    memory_status = result[2] if len(result) > 2 else "unknown"
                except asyncio.CancelledError:
                    if routing is not None:
                        routing.revoke()
                    # A model that propagates cancellation has not confirmed checkpoint cleanup.
                    with anyio.CancelScope(shield=True):
                        await record_failure("CHECKPOINT_RECOVERY_REQUIRED", partial, True)
                        await finalize_admission()
                    await queue.put(("error", {
                        "code": "CHECKPOINT_RECOVERY_REQUIRED",
                        "message": "生成异常中断，请使用新会话或先核对上下文。",
                    }))
                    return
                except Exception as exc:
                    if routing is not None:
                        routing.revoke()
                    if isinstance(exc, RunLimitError):
                        code = exc.code
                    elif isinstance(exc, GraphRecursionError):
                        code = "RUN_STEP_LIMIT_EXCEEDED"
                    elif isinstance(exc, TimeoutError) and deadline_scope and deadline_scope.expired():
                        code = "RUN_DEADLINE_EXCEEDED"
                    else:
                        code = None
                    if code is not None:
                        message = MODEL_ERROR_MESSAGES[code]
                    elif getattr(exc, "code", None) in GATEWAY_ERROR_MESSAGES:
                        code = exc.code
                        message = GATEWAY_ERROR_MESSAGES[code]
                    else:
                        failure = classify_model_error(exc)
                        code, message = failure or (
                            "GENERATION_FAILED", "生成回复失败，请使用新的 request_id 重试。"
                        )
                    # SDK 异常正文可能含上游响应或用户输入，只记录稳定分类。
                    logger.error("Chat generation failed; request_id=%s code=%s", turn.request_id, code)
                    await record_failure(code, partial)
                    await finalize_admission()
                    await queue.put(("usage", usage_payload(usage)))
                    await queue.put(("error", {"code": code, "message": message}))
                    return

                if routing is not None:
                    routing.revoke()
                if status not in {"done", "stopped"}:
                    raise ValueError("Unexpected chat terminal status")
                # Cancellation converted to 'stopped' by the agent must still be persisted.
                with anyio.CancelScope(shield=True):
                    if status == "stopped":
                        # Cancelling an in-flight partial write can invalidate the
                        # request's transaction even after checkpoint cleanup succeeds.
                        await turn.db.rollback()
                    answer_event = await turn.append_event(
                        "answer", "completed" if status == "done" else "stopped",
                        "回答已生成" if status == "done" else "回答已停止",
                    )
                    await queue.put(("agent_step", answer_event))
                    memory_event = await turn.append_event(
                        "memory", "failed" if memory_status == "failed" else
                        "skipped" if memory_status in {"skipped", "unknown"} else "completed",
                        {"saved": "记忆已保存", "unchanged": "记忆无变更", "failed": "记忆保存失败",
                         "skipped": "本轮无需保存记忆", "unknown": "记忆状态未知"}.get(memory_status, "记忆状态未知"),
                    )
                    await queue.put(("agent_step", memory_event))
                    await turn.finish("completed" if status == "done" else "stopped", answer or "",
                                      memory_status=memory_status)
                    if status == "stopped":
                        # rollback() expires the ORM instance used by terminal_event.
                        await turn.db.refresh(turn.assistant)
                    # 预算清理可能 rollback 并过期 ORM；先捕获已持久化终态的纯值，
                    # 仍等清理完成后再发送，避免迟读触发隐式异步数据库查询。
                    completed_event = terminal_event(turn)
                    # 先结算和清理，再发 SSE 终止事件；断线不能打断已确认终态的清理。
                    await finalize_admission()
                await queue.put(("usage", usage_payload(usage)))
                await queue.put(completed_event)
                logger.info(
                    "chat_gateway request_id=%s status=%s duration_ms=%d first_token_ms=%s",
                    turn.request_id, status, int((time.monotonic() - started_at) * 1000),
                    int((first_token_at - started_at) * 1000) if first_token_at else "missing",
                )
            except Exception:
                logger.exception("Saving chat result failed; request_id=%s", turn.request_id)
                with anyio.CancelScope(shield=True):
                    try:
                        await turn.db.rollback()
                        await record_failure("CHECKPOINT_RECOVERY_REQUIRED", partial, True)
                        await finalize_admission()
                    except Exception:
                        logger.exception("Could not mark interrupted request_id=%s", turn.request_id)
                await queue.put(("error", {"code": "SAVE_FAILED", "message": "保存对话失败，执行结果待核对；请勿直接重复生成。"}))
            finally:
                if admitted:
                    await finalize_admission()
                if metering_token is not None:
                    active_metered_run.reset(metering_token)
                active_model_profile.reset(profile_token)

        producer = asyncio.create_task(produce())
        try:
            yield ": connected\n\n"
            while True:
                name, payload = await queue.get()
                yield encode_event(name, payload)
                if name in {"done", "stopped", "error"}:
                    break
        finally:
            # Also runs when the client disconnects, before the DB and execution lock close.
            if not producer.done():
                if routing is not None:
                    routing.revoke()
                producer.cancel()
            with anyio.CancelScope(shield=True):
                try:
                    await producer
                except asyncio.CancelledError:
                    pass

    return StreamingResponse(
        replay() if turn.replayed else stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )
