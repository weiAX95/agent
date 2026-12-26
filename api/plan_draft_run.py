"""计划草稿的模型运行边界；不创建会话或正式学习计划。"""

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from typing import TypeVar

import anyio
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from api.run_admission import RunAdmission
from api.run_storage import new_plan_draft_run, transition_run
from src.agent.physical_transport import MeteredRun, active_metered_run
from src.agent.plan_draft_control import PlanDraftExecution, active_plan_draft_execution
from src.agent.run_policy import RunLimitError, RunLimits, RunStatus

logger = logging.getLogger(__name__)
PLAN_DRAFT_TIMEOUT_SECONDS = 1200
DraftInput = TypeVar("DraftInput")
DraftOutput = TypeVar("DraftOutput")


class PlanDraftRunStateError(RuntimeError):
    """模型结果已产生，但持久终态或预算清理未确认。"""


async def generate_metered_plan_draft(
    db: AsyncSession,
    owner_id: uuid.UUID,
    request: DraftInput,
    generator: Callable[[DraftInput], DraftOutput],
    admission: RunAdmission | None = None,
    trace_id: str | None = None,
    on_run_started: Callable[[uuid.UUID], None] | None = None,
) -> tuple[DraftOutput, uuid.UUID]:
    """先持久化 Run；启动回调使调用方可在模型或结算失败时关联同一运行。"""
    limits = RunLimits(max_steps=1, timeout_seconds=PLAN_DRAFT_TIMEOUT_SECONDS)
    execution = PlanDraftExecution(time.monotonic() + limits.timeout_seconds)
    run = new_plan_draft_run(owner_id, uuid.uuid4(), limits)
    # 准入失败时回滚会使 ORM 属性过期，终态写入和异常日志都使用预先保存的 ID。
    run_id = run.id
    try:
        db.add(run)
        await db.commit()
        if not await transition_run(db, run_id, RunStatus.CREATED, RunStatus.RUNNING):
            raise PlanDraftRunStateError("计划草稿 Run 无法启动")
        await db.commit()
    except BaseException:
        await db.rollback()
        raise

    admitted = False
    terminal = RunStatus.FAILED
    try:
        if on_run_started is not None:
            on_run_started(run_id)
        if admission is not None:
            await admission.admit(db, run_id, owner_id, limits.timeout_seconds)
            admitted = True
        token = active_metered_run.set(MeteredRun(run_id, owner_id, trace_id))
        execution_token = active_plan_draft_execution.set(execution)
        try:
            execution.check_active()
            worker = asyncio.create_task(run_in_threadpool(generator, request))
            try:
                draft = await asyncio.shield(worker)
            except asyncio.CancelledError:
                execution.cancelled.set()
                # 同步 HTTP 无法被强杀。先等已发送请求及其回执退出，禁止线程继续发送，
                # 再允许外层提交取消终态和结算，避免在途费用晚于预算释放。
                with anyio.CancelScope(shield=True):
                    while not worker.done():
                        try:
                            await asyncio.shield(worker)
                        except asyncio.CancelledError:
                            continue
                        except BaseException:
                            break
                raise
            except Exception:
                # SDK 可能包装发送前的截止时间异常；终态仍以本次运行边界为准。
                execution.check_active()
                raise
            execution.check_active()
        finally:
            active_plan_draft_execution.reset(execution_token)
            active_metered_run.reset(token)
        terminal = RunStatus.SUCCEEDED
        return draft, run_id
    except asyncio.CancelledError:
        execution.cancelled.set()
        terminal = RunStatus.CANCELLED
        raise
    except RunLimitError as exc:
        if exc.code == "RUN_DEADLINE_EXCEEDED":
            terminal = RunStatus.TIMED_OUT
        raise
    finally:
        # 客户端取消也要先提交终态，再结算并释放 Redis 租约。
        with anyio.CancelScope(shield=True):
            try:
                if not await transition_run(db, run_id, RunStatus.RUNNING, terminal):
                    raise PlanDraftRunStateError("计划草稿 Run 终态待核对")
                await db.commit()
                if admitted:
                    await admission.after_execution(db, run_id, owner_id)
            except BaseException as exc:
                await db.rollback()
                logger.exception("Plan draft finalization needs review; run_id=%s", run_id)
                raise PlanDraftRunStateError("计划草稿执行状态待核对") from exc
