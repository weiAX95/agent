"""按当前业务记录生成可追溯的下一任务建议。"""

import uuid

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models import LearningPath, Task, Topic


async def describe_next_task(db: AsyncSession, path_id: uuid.UUID, owner_id: str) -> dict:
    path = await db.get(LearningPath, path_id)
    if path is None or path.deleted_at is not None:
        raise HTTPException(status_code=404, detail="计划不存在")
    if path.owner_id != owner_id:
        raise HTTPException(status_code=403, detail="无权访问此计划")
    rows = (await db.execute(
        select(Task, Topic).join(Topic, Task.topic_id == Topic.id)
        .where(Topic.path_id == path_id)
        .order_by(Topic.order_index, Task.order_index, Task.created_at, Task.id)
    )).all()
    counts = {status: sum(task.status == status for task, _ in rows)
              for status in ("todo", "in_progress", "done")}
    selected = next(((task, topic) for task, topic in rows if task.status == "in_progress"), None)
    if selected is None:
        selected = next(((task, topic) for task, topic in rows if task.status == "todo"), None)
    if selected is None:
        message = "当前计划没有未完成任务；请核对实际完成情况。" if rows else "当前计划还没有任务。"
        suggestion = None
    else:
        task, topic = selected
        message = ("这项任务已标记为进行中，建议继续处理。" if task.status == "in_progress"
                   else "按计划顺序，建议从这项待办任务开始。")
        suggestion = {"task_id": str(task.id), "topic_id": str(topic.id),
                      "topic_title": topic.title, "title": task.title,
                      "status": task.status, "deliverable": task.deliverable,
                      "done_criteria": task.done_criteria}
    return {"path_id": str(path_id), "counts": counts,
            "suggestion": suggestion, "reason": message}
