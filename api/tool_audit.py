"""工具审计单独提交，避免并行 ToolNode 共用聊天事务。"""

from sqlalchemy import select

from api.db import AsyncSessionLocal
from api.models import AgentRun, ChatSession, ToolAuditEvent, User
from src.agent.tool_guard import ToolSession
from src.agent.run_policy import RunStatus


async def append_tool_event(session: ToolSession, **fields) -> None:
    controller = session.controller
    async with AsyncSessionLocal() as db:
        if fields["phase"] == "start":
            permitted = await db.scalar(
                select(AgentRun.id)
                .join(ChatSession, ChatSession.id == AgentRun.session_id)
                .join(User, User.id == ChatSession.owner_id)
                .where(
                    AgentRun.id == controller.run_id,
                    AgentRun.request_id == controller.request_id,
                    AgentRun.owner_id == controller.owner_id,
                    AgentRun.session_id == session.session_id,
                    AgentRun.status == RunStatus.RUNNING,
                    AgentRun.recovery_required.is_(False),
                    ChatSession.owner_id == controller.owner_id,
                    ChatSession.deleted_at.is_(None), User.is_active.is_(True),
                )
            )
            if permitted is None:
                raise PermissionError
        db.add(ToolAuditEvent(owner_id=controller.owner_id, run_id=controller.run_id, **fields))
        await db.commit()
