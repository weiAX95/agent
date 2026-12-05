"""只读取当前用户业务任务的聊天工具。"""

import json
import uuid
from typing import TypedDict

from langchain.tools import ToolRuntime
from langchain_core.tools import tool
from sqlalchemy import select

from api.db import AsyncSessionLocal
from api.models import LearningPath
from api.plan_review import review_context
from api.task_progress import describe_next_task


class ChatAgentContext(TypedDict):
    system_prompt: str
    user_id: str


@tool
async def read_today_tasks(path_id: str | None = None, *, runtime: ToolRuntime[ChatAgentContext]) -> str:
    """读取已保存计划的实际任务状态并建议下一项。多计划时先列计划供用户选择；不要推测完成情况。"""
    context = runtime.context
    user_id = context.get("user_id") if isinstance(context, dict) else None
    if not isinstance(user_id, str) or not user_id:
        return json.dumps({"status": "unavailable", "reason": "当前用户身份不可用"}, ensure_ascii=False)
    async with AsyncSessionLocal() as db:
        plans = (await db.scalars(select(LearningPath).where(
            LearningPath.owner_id == user_id,
            LearningPath.deleted_at.is_(None),
            LearningPath.status == "active",
        ).order_by(LearningPath.created_at.desc(), LearningPath.id.desc()))).all()
        if path_id is None:
            if not plans:
                result = {"status": "no_plan", "reason": "当前没有进行中的计划"}
            elif len(plans) > 1:
                result = {"status": "needs_selection", "plans": [
                    {"id": str(plan.id), "title": plan.title} for plan in plans[:20]
                ], "reason": "有多个进行中的计划，请用户指定一个"}
            else:
                result = {"status": "ok", "data": await describe_next_task(db, plans[0].id, user_id)}
        else:
            try:
                selected_id = uuid.UUID(path_id)
            except ValueError:
                result = {"status": "invalid_plan", "reason": "计划标识无效"}
            else:
                selected = next((plan for plan in plans if plan.id == selected_id), None)
                result = ({"status": "ok", "data": await describe_next_task(db, selected.id, user_id)}
                          if selected else {"status": "not_found", "reason": "当前用户没有该进行中计划"})
    return json.dumps(result, ensure_ascii=False)


@tool
async def read_plan_review(path_id: str | None = None, *, runtime: ToolRuntime[ChatAgentContext]) -> str:
    """读取当前用户的计划复盘事实、任务进展与成果摘要。只读；多计划时先请用户选择。"""
    context = runtime.context
    user_id = context.get("user_id") if isinstance(context, dict) else None
    if not isinstance(user_id, str) or not user_id:
        return json.dumps({"status": "unavailable", "reason": "当前用户身份不可用"}, ensure_ascii=False)
    async with AsyncSessionLocal() as db:
        if path_id is None:
            plans = (await db.scalars(select(LearningPath).where(
                LearningPath.owner_id == user_id,
                LearningPath.deleted_at.is_(None),
                LearningPath.status == "active",
            ).order_by(LearningPath.created_at.desc(), LearningPath.id.desc()))).all()
            if not plans:
                result = {"status": "no_plan", "reason": "当前没有进行中的计划"}
            elif len(plans) > 1:
                result = {"status": "needs_selection", "plans": [
                    {"id": str(plan.id), "title": plan.title} for plan in plans[:20]
                ], "reason": "有多个进行中的计划，请用户指定一个"}
            else:
                result = {"status": "ok", "data": await review_context(db, plans[0].id, user_id)}
        else:
            try:
                selected_id = uuid.UUID(path_id)
            except ValueError:
                result = {"status": "invalid_plan", "reason": "计划标识无效"}
            else:
                selected = await db.scalar(select(LearningPath.id).where(
                    LearningPath.id == selected_id,
                    LearningPath.owner_id == user_id,
                    LearningPath.deleted_at.is_(None),
                ))
                result = ({"status": "ok", "data": await review_context(db, selected_id, user_id)}
                          if selected else {"status": "not_found", "reason": "当前用户没有该计划"})
    return json.dumps(result, ensure_ascii=False)
