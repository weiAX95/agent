"""已授权聊天的增量事件日志。续传从不取得执行锁或调度模型。"""

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, select
from starlette.responses import Response, StreamingResponse

from api.chat_storage import ChatTurn, owned_session
from api.models import ChatMessage, ChatStreamEvent, User
from src.agent.chat_guardrails import GuardrailViolation, check_input, check_output, guardrail_version
from src.agent.tool_policy import permissions_for

logger = logging.getLogger(__name__)
REPLAY_WINDOW = timedelta(hours=24)
HEADERS = {"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"}
_CURSOR = re.compile(r"([a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}):(0|[1-9][0-9]{0,8})")


async def authorize_chat(db, owner, session_id):
    """JWT 只提供身份。执行或读取聊天时额外验证账号当前仍然有效。"""
    session = await owned_session(db, owner, session_id)
    if not await db.scalar(select(User.is_active).where(User.id == owner)):
        raise HTTPException(404, "请求不可用")
    return session


def check_chat_input(request):
    """在创建消息、自动标题、Run 和计费记录前拒绝敏感输入。"""
    try:
        check_input(request.message)
    except GuardrailViolation as exc:
        logger.warning("chat_guard request_id=%s stage=input reason=%s", request.request_id, exc.reason)
        raise HTTPException(422, {"code": exc.code, "message": "消息含有敏感内容，请移除后重试。"}) from None


def stream_scope(owner, profile):
    # 只存策略摘要。用户与会话归属另由关系查询逐批验证，不能仅凭游标授权。
    material = [str(owner), profile, sorted(permissions_for(owner)), guardrail_version(),
                os.getenv("GATEWAY_WEB_ALLOWED_HOSTS", ""), os.getenv("GATEWAY_EXACT_CACHE_VERSION", "")]
    return hashlib.sha256(json.dumps(material, ensure_ascii=True).encode()).hexdigest()


class StreamJournal:
    """单生产者在提交后才发布编号。数据库事务不跨网络发送或等待消费者。"""

    def __init__(self, turn, queue):
        self.turn = turn
        self.queue = queue
        self.sequence = 0
        self.pending = ""
        self.flushed_at = None

    def _row(self, seq, kind, payload):
        return ChatStreamEvent(message_id=self.turn.assistant_id, sequence=seq,
                               kind=kind, payload=payload)

    async def open(self):
        if self.turn.stream_ready:
            return
        # 直接调用持久化执行器的内部入口也需要可续传的起点。
        scope = stream_scope(self.turn.owner_id, self.turn.assistant.model_profile)
        self.turn.db.add(self._row(0, "scope", {"version": scope}))
        await self.turn.db.commit()

    async def token(self, part):
        if not part:
            return
        self.pending += part
        # 首片立即发送，后续按时间和长度合并，避免每个子词都单独提交。
        if (self.flushed_at is None or len(self.pending) >= 256
                or time.monotonic() - self.flushed_at >= 0.05):
            await self.flush()

    async def flush(self, step=None):
        entries = []
        if self.pending:
            entries.append(("token", {"content": self.pending}))
        if step is not None:
            entries.append(("agent_step", step))
        if not entries:
            return
        db = self.turn.db
        for offset, (kind, payload) in enumerate(entries, 1):
            db.add(self._row(self.sequence + offset, kind, payload))
        try:
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
        self.pending = ""
        self.flushed_at = time.monotonic()
        for kind, payload in entries:
            self.deliver(kind, payload)

    async def finish(self, usage, *args, **kwargs):
        """用量与聊天终态同时提交。终态固定为最后一条增量的下一号。"""
        await self.flush()
        if usage is not None:
            self.turn.db.add(self._row(self.sequence + 1, "usage", usage))
        await self.turn.finish(*args, **kwargs)
        if usage is not None:
            self.deliver("usage", usage)

    def deliver(self, name, payload):
        self.sequence += 1
        self.queue.put_nowait((name, payload, f"{self.turn.assistant_id}:{self.sequence}"))


async def _read_page(db, owner, request, profile, message_id, offset):
    """分页重查账号、会话与策略。原请求活跃时也只读已提交的连续前缀。"""
    session = await authorize_chat(db, owner, request.session_id)
    pair = (await db.scalars(select(ChatMessage).where(
        ChatMessage.session_id == session.id, ChatMessage.request_id == request.request_id,
    ).execution_options(populate_existing=True))).all()
    by_role = {row.role: row for row in pair}
    answer = by_role.get("assistant")
    original = by_role.get("user")
    if not answer or not original or answer.id != message_id:
        raise HTTPException(404, "请求不可用")
    if original.content != request.message or original.model_profile != profile or answer.model_profile != profile:
        raise HTTPException(409, "续传必须使用原消息与模型档位")
    meta = await db.get(ChatStreamEvent, (message_id, 0), populate_existing=True)
    if not meta:
        raise HTTPException(410, "无此续传记录，请重新打开会话")
    created = meta.created_at
    if (created if created.tzinfo else created.replace(tzinfo=UTC)) <= datetime.now(UTC) - REPLAY_WINDOW:
        raise HTTPException(410, "续传记录已过期，请重新打开会话")
    if meta.payload.get("version") != stream_scope(owner, profile):
        raise HTTPException(409, "权限或内容策略已变化，请重新打开会话")
    last = await db.scalar(select(func.max(ChatStreamEvent.sequence)).where(
        ChatStreamEvent.message_id == message_id))
    if last is None:
        raise HTTPException(410, "续传记录已过期，请重新打开会话")
    complete = answer.status != "streaming"
    if offset > last + int(complete):
        raise HTTPException(409, "续传游标超过已提交范围")
    rows = (await db.scalars(select(ChatStreamEvent).where(
        ChatStreamEvent.message_id == message_id,
        ChatStreamEvent.sequence > offset,
        ChatStreamEvent.sequence <= last,
    ).order_by(ChatStreamEvent.sequence).limit(64))).all()
    events = []
    for row in rows:
        if row.sequence != offset + 1:
            raise HTTPException(410, "续传记录不完整，请重新打开会话")
        events.append((row.kind, row.payload, row.sequence))
        offset += 1
    if not events and offset < last:
        raise HTTPException(410, "续传记录不完整，请重新打开会话")
    if complete and offset == last:
        # 终态从与 Run 同一事务提交的消息生成。即使最后一次发送途中断线也无需重跑。
        from api.chat_stream import terminal_event
        if answer.status in {"completed", "stopped"}:
            try:
                check_output(answer.content)
            except GuardrailViolation:
                raise HTTPException(409, "当前内容策略不允许重放") from None
        event = terminal_event(ChatTurn(db, session, answer, original.content, replayed=True))
        events.append((*event, last + 1))
    await db.commit()
    return events, complete and offset >= last


async def resume_response(db, owner, request, profile, cursor):
    match = _CURSOR.fullmatch(cursor)
    if not match:
        raise HTTPException(400, "无效的 Last-Event-ID")
    message_id, position = uuid.UUID(match[1]), int(match[2])
    page, done = await _read_page(db, owner, request, profile, message_id, position)
    headers = {**HEADERS, "X-Chat-Stream-ID": cursor}
    if not page and done:
        return Response(status_code=204, headers=headers)

    async def follow(events, ended, offset):
        from api.chat_stream import encode_event
        # 进程异常退出不能让跟随连接无限等待，不对失联的 Run 作任何写操作。
        deadline = time.monotonic() + 180
        heartbeat = time.monotonic()
        while True:
            for name, payload, offset in events:
                yield encode_event(name, payload, f"{message_id}:{offset}")
            if ended or time.monotonic() >= deadline:
                return
            if not events:
                if time.monotonic() - heartbeat >= 10:
                    yield ": waiting\n\n"
                    heartbeat = time.monotonic()
                await asyncio.sleep(0.25)
            try:
                events, ended = await _read_page(db, owner, request, profile, message_id, offset)
            except HTTPException as exc:
                # SSE 头已发出；结束流后，客户端下次带同一游标请求可得到明确的 HTTP 拒绝。
                logger.info("chat_resume request_id=%s status=%s", request.request_id, exc.status_code)
                return

    return StreamingResponse(follow(page, done, position), media_type="text/event-stream", headers=headers)
