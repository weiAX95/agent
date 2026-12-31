"""Short business transactions; caller holds the session execution lock."""

import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

import anyio
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from src.agent.checkpoint import checkpoint_lock_id, make_thread_id

from api.models import AgentRun, ChatLog, ChatMessage, ChatRunEvent, ChatSession, ChatStreamEvent
from api.run_storage import mark_run_recovery_required, new_run, record_run_step, transition_run
from src.agent.run_policy import RunController, RunLimitError, RunLimits, RunStatus


async def create_session(db: AsyncSession, owner: uuid.UUID, title: str) -> ChatSession:
    session_id = uuid.uuid4()
    session = ChatSession(
        id=session_id,
        owner_id=owner,
        title=title.strip() or "新会话",
        checkpoint_thread_id=make_thread_id(str(owner), str(session_id)),
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session


async def owned_session(db: AsyncSession, owner: uuid.UUID, session_id: uuid.UUID):
    session = await db.scalar(
        select(ChatSession)
        .where(
            ChatSession.id == session_id,
            ChatSession.owner_id == owner,
            ChatSession.deleted_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if session is None:
        raise HTTPException(404, "会话不存在或不可访问，请先创建会话")
    return session


@asynccontextmanager
async def session_execution_lock(pool, owner: uuid.UUID, session_id: uuid.UUID):
    """Session-level lock survives message commits; never return a locked connection."""
    key = checkpoint_lock_id(str(owner), str(session_id))
    async with pool.connection() as connection:
        try:
            with anyio.CancelScope(shield=True):
                cursor = await connection.execute(
                    "SELECT pg_try_advisory_lock(%s) AS acquired", (key,)
                )
                row = await cursor.fetchone()
        except BaseException:
            # Cancellation may occur after PostgreSQL acquired the lock but before fetch.
            with anyio.CancelScope(shield=True):
                await connection.close()
            raise
        if not row["acquired"]:
            raise HTTPException(409, "该会话正在生成，请结束后再发送")
        try:
            yield
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await connection.execute("SELECT pg_advisory_unlock(%s)", (key,))
                except BaseException:
                    # A broken connection must not carry a session lock back to the pool.
                    await connection.close()
                    raise


@dataclass
class ChatTurn:
    db: AsyncSession
    session: ChatSession
    assistant: ChatMessage
    user_content: str
    replayed: bool = False
    run_id: uuid.UUID | None = None
    assistant_id: uuid.UUID = field(init=False)
    session_id: uuid.UUID = field(init=False)
    owner_id: uuid.UUID = field(init=False)
    request_id: uuid.UUID = field(init=False)
    event_sequence: int = 0
    stream_ready: bool = False

    def __post_init__(self):
        # Retain identifiers even when SQLAlchemy expires ORM objects after rollback.
        self.assistant_id = self.assistant.id
        self.session_id = self.session.id
        self.owner_id = self.session.owner_id
        self.request_id = self.assistant.request_id

    @property
    def log_id(self):
        return (
            self.assistant_id
            if self.assistant.status in ("completed", "stopped")
            else None
        )

    async def start_run(self):
        """模型执行前提交 CAS；若已被其他路径启动则禁止重复调用。"""
        if self.replayed or self.run_id is None:
            raise ValueError("重放请求没有可启动的 Run")
        try:
            stored = await self.db.get(AgentRun, self.run_id)
            if stored is None:
                raise RuntimeError("Run 持久记录不存在")
            if not await transition_run(self.db, self.run_id, RunStatus.CREATED, RunStatus.RUNNING):
                raise RuntimeError("Run 无法启动，需要核对持久状态")
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise
        deadline = stored.deadline_at
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        remaining = (deadline - datetime.now(UTC)).total_seconds()
        if remaining <= 0:
            raise RunLimitError("RUN_DEADLINE_EXCEEDED")
        controller = RunController(
            run_id=self.run_id, request_id=self.request_id, owner_id=self.owner_id,
            limits=RunLimits(max_steps=stored.max_steps, timeout_seconds=remaining),
        )
        controller.start()
        return controller

    async def record_step(self, step: int):
        """把图调度步数持久化，CAS 防止同一步在竞争或重试后重复计数。"""
        if self.run_id is None:
            raise RuntimeError("Run 持久记录不存在")
        try:
            if not await record_run_step(self.db, self.run_id, step):
                raise RuntimeError("Run 步数冲突，需要核对执行状态")
            await self.db.commit()
        except BaseException:
            await self.db.rollback()
            raise

    async def append_event(self, stage: str, status: str, summary: str, sources=None):
        if self.replayed:
            raise ValueError("Cannot append to a replayed turn")
        self.event_sequence += 1
        event = ChatRunEvent(
            id=uuid.uuid4(), message_id=self.assistant_id,
            sequence=self.event_sequence, stage=stage, status=status,
            summary=summary[:240], sources=(sources or [])[:5],
        )
        try:
            self.db.add(event)
            await self.db.commit()
            await self.db.refresh(event)
        except BaseException:
            await self.db.rollback()
            raise
        return {
            "id": str(event.id), "message_id": str(self.assistant_id),
            "sequence": event.sequence, "stage": event.stage,
            "status": event.status, "summary": event.summary,
            "sources": event.sources, "created_at": event.created_at.isoformat(),
        }

    async def save_partial(self, content: str):
        await self.db.execute(
            update(ChatMessage)
            .where(
                ChatMessage.id == self.assistant_id,
                ChatMessage.status == "streaming",
            )
            .values(content=content, updated_at=datetime.now(UTC))
        )
        await self.db.commit()

    async def finish(self, status: str, content: str, error_code: str | None = None,
                     memory_status: str | None = None):
        if status not in {"completed", "stopped", "failed", "interrupted"}:
            raise ValueError("Invalid terminal message status")
        if memory_status not in {None, "saved", "unchanged", "skipped", "failed", "unknown"}:
            raise ValueError("Invalid memory status")
        now = datetime.now(UTC)
        try:
            result = await self.db.execute(
                update(ChatMessage)
                .where(
                    ChatMessage.id == self.assistant_id,
                    ChatMessage.status == "streaming",
                )
                .values(
                    content=content,
                    status=status,
                    error_code=error_code,
                    memory_status=memory_status,
                    updated_at=now,
                    finished_at=now,
                )
            )
            if not result.rowcount and self.run_id is not None:
                # 另一 Worker 已裁决该消息；本请求不能把未获胜的结果当作成功返回。
                raise RuntimeError("消息终态已由其他 Worker 提交")
            if result.rowcount:
                if self.run_id is not None and status != "interrupted":
                    # 消息终态与 Run 终态共用事务，竞争失败则一并回滚。
                    target = {
                        "completed": RunStatus.SUCCEEDED,
                        "stopped": RunStatus.CANCELLED,
                        "failed": RunStatus.FAILED,
                    }[status]
                    if error_code == "RUN_DEADLINE_EXCEEDED":
                        target = RunStatus.TIMED_OUT
                    if not await transition_run(
                        self.db, self.run_id, RunStatus.RUNNING, target, now
                    ):
                        raise RuntimeError("Run 终态冲突，消息状态已回滚")
                elif self.run_id is not None and status == "interrupted":
                    if not await mark_run_recovery_required(self.db, self.run_id):
                        raise RuntimeError("Run 恢复标志冲突，消息状态已回滚")
                await self.db.execute(
                    update(ChatSession)
                    .where(
                        ChatSession.id == self.session_id,
                    )
                    .values(last_message_at=now, updated_at=now)
                )
                if status in {"completed", "stopped"}:
                    answer = content + (
                        "\n\n[本轮已停止生成]" if status == "stopped" else ""
                    )
                    self.db.add(
                        ChatLog(
                            id=self.assistant_id,
                            user_id=str(self.owner_id),
                            session_id=str(self.session_id),
                            message=self.user_content,
                            answer=answer,
                        )
                    )
            await self.db.commit()
            if result.rowcount:
                self.assistant.memory_status = memory_status
        except BaseException:
            await self.db.rollback()
            raise
        return self.assistant_id if status in {"completed", "stopped"} else None

    async def interrupt_if_streaming(self):
        await self.db.rollback()
        result = await self.db.execute(
            update(ChatMessage)
            .where(
                ChatMessage.id == self.assistant_id,
                ChatMessage.status == "streaming",
            )
            .values(
                status="interrupted",
                error_code="CHECKPOINT_RECOVERY_REQUIRED",
                updated_at=datetime.now(UTC),
                finished_at=datetime.now(UTC),
            )
        )
        if result.rowcount and self.run_id is not None:
            if not await mark_run_recovery_required(self.db, self.run_id):
                await self.db.rollback()
                raise RuntimeError("Run 恢复标志冲突，消息状态已回滚")
        await self.db.commit()


async def begin_turn(db, owner, session_id, request_id, message, model_profile="default", *, stream_scope=None):
    """Reserve a pair or replay a terminal result. Must run under execution lock."""
    session = await owned_session(db, owner, session_id)
    if session.checkpoint_thread_id != make_thread_id(str(owner), str(session_id)):
        raise HTTPException(409, "此会话需要先完成旧线程映射迁移")
    rows = (
        await db.scalars(
            select(ChatMessage).where(
                ChatMessage.session_id == session_id,
                ChatMessage.request_id == request_id,
            )
        )
    ).all()
    if rows:
        by_role = {row.role: row for row in rows}
        if set(by_role) != {"user", "assistant"}:
            raise HTTPException(409, "会话消息不完整，需要恢复后再使用")
        if by_role["user"].content != message or by_role["user"].model_profile != model_profile:
            raise HTTPException(409, "同一 request_id 不能更换消息或模型档位")
        assistant = by_role["assistant"]
        if assistant.status != "streaming":
            return ChatTurn(db, session, assistant, message, replayed=True)

    # Holding the advisory lock proves no other conforming worker is executing.
    # An orphan might already have updated its checkpoint; never rerun blindly.
    stale = await db.scalar(
        select(ChatMessage)
        .where(
            ChatMessage.session_id == session_id,
            ChatMessage.role == "assistant",
            (ChatMessage.status == "streaming")
            | (
                (ChatMessage.status == "interrupted")
                & (ChatMessage.error_code == "CHECKPOINT_RECOVERY_REQUIRED")
            ),
        )
        .limit(1)
    )
    if stale is not None:
        if stale.status == "streaming":
            stale.status = "interrupted"
            stale.error_code = "CHECKPOINT_RECOVERY_REQUIRED"
            stale.finished_at = stale.updated_at = datetime.now(UTC)
            run_id = await db.scalar(select(AgentRun.id).where(
                AgentRun.assistant_message_id == stale.id
            ))
            if run_id is not None and not await mark_run_recovery_required(db, run_id):
                await db.rollback()
                raise HTTPException(409, "Run 状态冲突，需要人工核对")
            await db.commit()
        raise HTTPException(409, "上次执行异常中断，需要核对上下文；请使用新会话")

    now = datetime.now(UTC)
    seq = session.next_message_seq
    user = ChatMessage(
        id=uuid.uuid4(),
        session_id=session_id,
        request_id=request_id,
        seq=seq,
        role="user",
        model_profile=model_profile,
        content=message,
        status="completed",
        finished_at=now,
    )
    assistant = ChatMessage(
        id=uuid.uuid4(),
        session_id=session_id,
        request_id=request_id,
        seq=seq + 1,
        role="assistant",
        model_profile=model_profile,
        content="",
        status="streaming",
    )
    session.next_message_seq += 2
    if session.last_message_at is None and session.title == "新会话":
        session.title = message.strip()[:200]
    session.last_message_at = session.updated_at = now
    run = new_run(owner, session_id, request_id, assistant.id, RunLimits(), now)
    # 两条消息与执行事实一次提交；失败不能留下孤立的 Run。
    db.add_all([user, assistant])
    await db.flush()
    db.add(run)
    if stream_scope is not None:
        # 在响应头发出前与消息一起提交 0 号游标，首帧丢失也能读取同一执行。
        db.add(ChatStreamEvent(message_id=assistant.id, sequence=0, kind="scope",
                               payload={"version": stream_scope}))
    await db.commit()
    return ChatTurn(db, session, assistant, message, run_id=run.id, stream_ready=stream_scope is not None)
