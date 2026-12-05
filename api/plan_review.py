"""读取当前用户的计划事实，供复盘和后续调整草稿使用。"""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.models import LearningPath, Topic


async def review_context(db: AsyncSession, path_id: uuid.UUID, owner_id: str) -> dict:
    path = await db.scalar(
        select(LearningPath)
        .where(LearningPath.id == path_id, LearningPath.deleted_at.is_(None))
        .options(selectinload(LearningPath.topics).selectinload(Topic.tasks))
    )
    if path is None:
        raise HTTPException(404, "计划不存在")
    if path.owner_id != owner_id:
        raise HTTPException(403, "无权访问此计划")

    counts = {status: 0 for status in ("todo", "in_progress", "done")}
    topics = []
    for topic in sorted(path.topics, key=lambda item: (item.order_index, str(item.id))):
        tasks = []
        for task in sorted(topic.tasks, key=lambda item: (item.order_index, str(item.id))):
            if task.status in counts:
                counts[task.status] += 1
            tasks.append({
                "id": str(task.id), "title": task.title,
                "description": task.description,
                "deliverable": task.deliverable,
                "done_criteria": task.done_criteria,
                "status": task.status,
                "due_date": task.due_date.isoformat() if task.due_date else None,
                "completed_at": task.completed_at.isoformat() if task.completed_at else None,
                "result_summary": None,
            })
        topics.append({"id": str(topic.id), "title": topic.title, "tasks": tasks})
    return {
        "path_id": str(path.id), "title": path.title,
        "summary": path.description, "expected_weeks": path.expected_weeks,
        "status": path.status, "counts": counts, "topics": topics,
        "evidence_note": "任务状态来自数据库；目前没有实际成果记录，不能据此断言产出已完成。",
    }
