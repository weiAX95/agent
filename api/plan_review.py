"""读取当前用户的计划事实，供复盘和后续调整草稿使用。"""

import uuid

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.models import LearningPath, TaskProgressEntry, Topic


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

    task_ids = [task.id for topic in path.topics for task in topic.tasks]
    latest = {}
    if task_ids:
        ranked = select(
            TaskProgressEntry.id.label("record_id"),
            func.row_number().over(
                partition_by=(TaskProgressEntry.task_id, TaskProgressEntry.kind),
                order_by=(TaskProgressEntry.created_at.desc(), TaskProgressEntry.id.desc()),
            ).label("entry_rank"),
        ).where(TaskProgressEntry.task_id.in_(task_ids),
                TaskProgressEntry.owner_id == owner_id).subquery()
        rows = (await db.scalars(
            select(TaskProgressEntry).join(
                ranked, TaskProgressEntry.id == ranked.c.record_id,
            ).where(ranked.c.entry_rank == 1)
        )).all()
        latest = {(row.task_id, row.kind): row for row in rows}

    counts = {status: 0 for status in ("todo", "in_progress", "done")}
    topics = []
    for topic in sorted(path.topics, key=lambda item: (item.order_index, str(item.id))):
        tasks = []
        for task in sorted(topic.tasks, key=lambda item: (item.order_index, str(item.id))):
            progress = latest.get((task.id, "progress"))
            result = latest.get((task.id, "result"))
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
                "progress_summary": progress.summary if progress else None,
                "result_summary": result.summary if result else None,
                "result_recorded_at": result.created_at.isoformat() if result else None,
            })
        topics.append({"id": str(topic.id), "title": topic.title, "tasks": tasks})
    return {
        "path_id": str(path.id), "title": path.title,
        "summary": path.description, "expected_weeks": path.expected_weeks,
        "status": path.status, "counts": counts, "topics": topics,
        "evidence_note": "任务状态与摘要来自数据库中的用户记录；未记录或未经核验的实际成果不能据此推断。",
    }
