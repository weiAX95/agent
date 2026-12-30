"""聊天工具只能提议写入。登录用户在聊天结束后独立审批任务进展或成果。"""

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict
from sqlalchemy import DateTime, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.chat_storage import owned_session
from api.db import get_db
from api.models import (
    AgentRun, ChatSession, LearningPath, Task, TaskProgressEntry, ToolApproval, Topic, User,
)
from api.routers.sessions import owner_id as authenticated_owner
from src.agent.run_policy import RunStatus
from src.agent.tool_policy import permissions_for

router = APIRouter(prefix="/api/tool-approvals", tags=["tool-approvals"])
APPROVAL_TTL = timedelta(minutes=10)
WAITING = "waiting_approval"


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["approve", "reject"]


def _utc(value: datetime) -> datetime:
    # SQLite 离线测试丢弃时区，所有写入时间均为 UTC。
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


async def _now(db: AsyncSession) -> datetime:
    if db.get_bind().dialect.name == "postgresql":
        # 取得行锁后校时，避免把等待锁的时间算进剩余审批窗口。
        return await db.scalar(select(func.clock_timestamp(type_=DateTime(timezone=True))))
    return datetime.now(UTC)


@asynccontextmanager
async def _transaction(db: AsyncSession):
    try:
        yield
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "提案或记录标识冲突") from None
    except SQLAlchemyError:
        await db.rollback()
        raise HTTPException(503, "审批服务暂不可用") from None
    except BaseException:
        await db.rollback()
        raise


def _chat_scope(owner_id: uuid.UUID):
    return (
        # JWT 已签发后也可能停用账户，审批需重新检查用户状态。
        User.is_active.is_(True),
        AgentRun.owner_id == owner_id,
        AgentRun.run_kind == "chat",
        ChatSession.owner_id == owner_id,
        ChatSession.deleted_at.is_(None),
    )


def _path_scope(owner_id: uuid.UUID):
    return (
        LearningPath.owner_id == str(owner_id),
        LearningPath.deleted_at.is_(None),
        LearningPath.status == "active",
    )


async def _lock_task(db: AsyncSession, owner_id: uuid.UUID, task_id: uuid.UUID) -> None:
    # 与计划复盘确认保持同一锁顺序，先锁计划，再锁任务和主题并确认关系未变。
    path_id = await db.scalar(
        select(LearningPath.id).join(Topic, Topic.path_id == LearningPath.id)
        .join(Task, Task.topic_id == Topic.id)
        .where(Task.id == task_id, *_path_scope(owner_id))
        .with_for_update(of=LearningPath)
    )
    if path_id is None or await db.scalar(
        select(Task.id).join(Topic, Topic.id == Task.topic_id)
        .where(Task.id == task_id, Topic.path_id == path_id).with_for_update()
    ) is None:
        raise HTTPException(404, "任务不存在或不可用")


def _valid_utf8(value: str) -> bool:
    # JSON 可能含孤立代理字符，不能将其交给驱动编码或重新发往浏览器。
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


async def propose_progress(
    db: AsyncSession, *, owner_id: uuid.UUID, run_id: uuid.UUID,
    task_id: str, kind: str, summary: str,
) -> dict:
    """仅保存待审内容，重试不能覆盖原提案或延长有效期。"""
    if (not isinstance(owner_id, uuid.UUID) or not isinstance(run_id, uuid.UUID)
            or not isinstance(task_id, str) or kind not in ("progress", "result")
            or not isinstance(summary, str)):
        raise HTTPException(422, "提案参数无效")
    try:
        task = uuid.UUID(task_id)
    except ValueError:
        raise HTTPException(422, "任务标识无效") from None
    summary = summary.strip()
    if not 1 <= len(summary) <= 2000 or "\x00" in summary or not _valid_utf8(summary):
        raise HTTPException(422, "记录摘要无效")

    async with _transaction(db):
        # 同一 Run 的工具调用串行创建提案，结束后的迟到调用不得发起新审批。
        run = (await db.execute(
            select(AgentRun.status, AgentRun.recovery_required, AgentRun.deadline_at)
            .join(ChatSession, ChatSession.id == AgentRun.session_id)
            .join(User, User.id == AgentRun.owner_id)
            .where(AgentRun.id == run_id, *_chat_scope(owner_id)).with_for_update(key_share=True)
        )).one_or_none()
        if run is None:
            raise HTTPException(404, "聊天请求不存在")
        if run.status != RunStatus.RUNNING or run.recovery_required:
            raise HTTPException(409, "聊天请求不可提交提案")
        await _lock_task(db, owner_id, task)
        now = await _now(db)
        if _utc(run.deadline_at) <= now:
            raise HTTPException(409, "聊天请求已超时")
        existing = await db.scalar(select(ToolApproval).where(
            ToolApproval.run_id == run_id, ToolApproval.task_id == task,
            ToolApproval.owner_id == owner_id,
        ).execution_options(populate_existing=True))
        if existing is not None:
            if existing.kind != kind or existing.summary != summary:
                raise HTTPException(409, "同一请求已为此任务提交其他提案")
            if _utc(existing.expires_at) <= now:
                raise HTTPException(410, "提案已过期")
            return {"approval_id": str(existing.id), "status": existing.status}
        approval_id = uuid.uuid4()
        db.add(ToolApproval(
            id=approval_id, owner_id=owner_id, run_id=run_id, task_id=task,
            kind=kind, summary=summary, status=WAITING,
            created_at=now, expires_at=now + APPROVAL_TTL,
        ))
    return {"approval_id": str(approval_id), "status": WAITING}


@router.get("")
async def list_approvals(
    session_id: uuid.UUID, response: Response,
    current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """只显示当前会话已成功完成且仍可审批的提案，不返回聊天正文。"""
    owner = authenticated_owner(current_user)
    await owned_session(db, owner, session_id)
    rows = (await db.execute(
        select(ToolApproval, Task.title).join(AgentRun, AgentRun.id == ToolApproval.run_id)
        .join(ChatSession, ChatSession.id == AgentRun.session_id)
        .join(User, User.id == AgentRun.owner_id)
        .join(Task, Task.id == ToolApproval.task_id).join(Topic, Topic.id == Task.topic_id)
        .join(LearningPath, LearningPath.id == Topic.path_id)
        .where(
            ToolApproval.owner_id == owner, ToolApproval.status == WAITING,
            ToolApproval.expires_at > await _now(db), AgentRun.session_id == session_id,
            AgentRun.status == RunStatus.SUCCEEDED, AgentRun.recovery_required.is_(False),
            *_chat_scope(owner), *_path_scope(owner),
        ).order_by(ToolApproval.created_at, ToolApproval.id)
    )).all()
    response.headers["Cache-Control"] = "no-store"
    return {"code": 0, "data": {"items": [{
        "id": str(item.id), "run_id": str(item.run_id), "task_id": str(item.task_id),
        "task_title": title, "kind": item.kind, "summary": item.summary, "status": item.status,
        "created_at": _utc(item.created_at).isoformat(), "expires_at": _utc(item.expires_at).isoformat(),
    } for item, title in rows]}, "message": "ok"}


@router.post("/{approval_id}/decision")
async def decide_approval(
    approval_id: uuid.UUID, request: ApprovalDecision, response: Response,
    current_user: dict = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """裁决和实际写入共享事务，审批请求不能指定或替换任何写入内容。"""
    owner = authenticated_owner(current_user)
    target = "approved" if request.decision == "approve" else "rejected"
    async with _transaction(db):
        row = (await db.execute(
            select(ToolApproval, AgentRun.status, AgentRun.recovery_required)
            .join(AgentRun, AgentRun.id == ToolApproval.run_id)
            .join(ChatSession, ChatSession.id == AgentRun.session_id)
            .join(User, User.id == AgentRun.owner_id)
            .where(ToolApproval.id == approval_id, ToolApproval.owner_id == owner,
                   *_chat_scope(owner))
            .with_for_update(key_share=True).execution_options(populate_existing=True)
        )).one_or_none()
        if row is None:
            raise HTTPException(404, "提案不存在")
        item, run_status, recovery_required = row
        task_id = item.task_id
        await _lock_task(db, owner, task_id)
        if run_status != RunStatus.SUCCEEDED or recovery_required:
            raise HTTPException(409, "仅能审批已成功完成的聊天请求")
        if item.status == "expired":
            raise HTTPException(410, "提案已过期")
        replayed = item.status == target
        if not replayed:
            if item.status != WAITING:
                raise HTTPException(409, "提案已有其他裁决")
            now = await _now(db)
            expired = _utc(item.expires_at) <= now
            if expired:
                target = "expired"
            changed = await db.execute(
                update(ToolApproval).where(
                    ToolApproval.id == approval_id, ToolApproval.owner_id == owner,
                    ToolApproval.status == WAITING,
                    ToolApproval.expires_at <= now if expired else ToolApproval.expires_at > now,
                ).values(status=target, decided_at=now).execution_options(synchronize_session=False)
            )
            if changed.rowcount != 1:
                raise HTTPException(409, "提案已变化，请重新读取")
            if target == "approved":
                # 审批可能跨进程、跨发布版本，落库前重新校验当下的授权。
                if "propose_task_progress" not in permissions_for(owner):
                    raise HTTPException(403, "记录任务进度的权限已撤销")
                db.add(TaskProgressEntry(
                    id=approval_id, task_id=task_id, owner_id=str(owner),
                    kind=item.kind, summary=item.summary, created_at=now,
                ))
    # 先持久化过期裁决，再向调用方返回 410。
    if target == "expired":
        raise HTTPException(410, "提案已过期")
    response.headers["Cache-Control"] = "no-store"
    return {"code": 0, "data": {
        "id": str(approval_id), "task_id": str(task_id), "status": target, "replayed": replayed,
    }, "message": "ok"}
