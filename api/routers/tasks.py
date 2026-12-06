import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.db import get_db
from api.models import LearningPath, Task, TaskProgressEntry, Topic
from api.task_progress import describe_next_task

router = APIRouter(prefix="/api", tags=["tasks"])


class CreateTaskRequest(BaseModel):
    topic_id: uuid.UUID
    title: str
    description: str | None = None
    priority: str = "medium"


class UpdateStatusRequest(BaseModel):
    status: str  # todo | in_progress | done
    expected_status: str | None = None


class RecordTaskProgressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    record_id: uuid.UUID
    kind: Literal["progress", "result"]
    summary: str = Field(min_length=1, max_length=2000)


def _progress_payload(entry: TaskProgressEntry) -> dict:
    return {"id": str(entry.id), "task_id": str(entry.task_id),
            "kind": entry.kind, "summary": entry.summary,
            "created_at": entry.created_at.isoformat()}


def _same_progress(entry: TaskProgressEntry, user_id: str, task_id: uuid.UUID,
                   request: RecordTaskProgressRequest) -> bool:
    return (entry.owner_id == user_id and entry.task_id == task_id
            and entry.kind == request.kind and entry.summary == request.summary)


async def _verify_task_ownership(
    task_id: uuid.UUID, user_id: str, db: AsyncSession
) -> Task:
    """校验任务归属，返回 Task 或抛出 HTTPException。"""
    task = await db.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    # 沿外键链路上溯校验
    topic = await db.get(Topic, task.topic_id)
    if not topic:
        raise HTTPException(status_code=404, detail="任务所属主题不存在")
    path = await db.get(LearningPath, topic.path_id)
    if not path or path.deleted_at is not None:
        raise HTTPException(status_code=404, detail="任务所属路径不存在")
    if path.owner_id != user_id:
        raise HTTPException(status_code=403, detail="无权访问此任务")
    return task


@router.post("/tasks/{task_id}/records")
async def record_task_progress(
    task_id: uuid.UUID,
    request: RecordTaskProgressRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["user_id"]
    await _verify_task_ownership(task_id, user_id, db)
    await db.scalar(select(Task.id).where(Task.id == task_id).with_for_update())
    existing = await db.get(TaskProgressEntry, request.record_id)
    if existing is not None:
        if not _same_progress(existing, user_id, task_id, request):
            raise HTTPException(409, "记录标识已用于其他内容")
        return {"code": 0, "data": {"record": _progress_payload(existing),
                                    "replayed": True}, "message": "ok"}
    entry = TaskProgressEntry(id=request.record_id, task_id=task_id,
                              owner_id=user_id, kind=request.kind,
                              summary=request.summary, created_at=datetime.now(UTC))
    db.add(entry)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        existing = await db.get(TaskProgressEntry, request.record_id)
        if existing is None or not _same_progress(existing, user_id, task_id, request):
            raise HTTPException(409, "记录标识已用于其他内容") from exc
        return {"code": 0, "data": {"record": _progress_payload(existing),
                                    "replayed": True}, "message": "ok"}
    await db.refresh(entry)
    response.status_code = 201
    return {"code": 0, "data": {"record": _progress_payload(entry),
                                "replayed": False}, "message": "ok"}


@router.get("/tasks/{task_id}/records")
async def list_task_progress(
    task_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    await _verify_task_ownership(task_id, current_user["user_id"], db)
    rows = (await db.scalars(
        select(TaskProgressEntry)
        .where(TaskProgressEntry.task_id == task_id,
               TaskProgressEntry.owner_id == current_user["user_id"])
        .order_by(TaskProgressEntry.created_at.desc(), TaskProgressEntry.id.desc())
        .limit(limit)
    )).all()
    return {"code": 0, "data": {"items": [_progress_payload(row) for row in rows]},
            "message": "ok"}


@router.get("/topics/{topic_id}/tasks")
async def list_tasks(
    topic_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    # 校验 topic 的父级归属
    topic = await db.get(Topic, topic_id)
    if not topic:
        raise HTTPException(status_code=404, detail="主题不存在")
    path = await db.get(LearningPath, topic.path_id)
    if not path or path.deleted_at is not None:
        raise HTTPException(status_code=404, detail="主题所属路径不存在")
    if path.owner_id != current_user["user_id"]:
        raise HTTPException(status_code=403, detail="无权访问此主题")

    stmt = select(Task).where(Task.topic_id == topic_id).order_by(Task.created_at)
    result = await db.execute(stmt)
    return {"code": 0, "data": result.scalars().all(), "message": "ok"}


@router.post("/tasks")
async def create_task(
    req: CreateTaskRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    # 校验 topic 归属
    topic = await db.get(Topic, req.topic_id)
    if not topic:
        raise HTTPException(status_code=404, detail="主题不存在")
    path = await db.get(LearningPath, topic.path_id)
    if not path or path.deleted_at is not None:
        raise HTTPException(status_code=404, detail="主题所属路径不存在")
    if path.owner_id != current_user["user_id"]:
        raise HTTPException(status_code=403, detail="无权在此主题下创建任务")

    # 与计划调整确认共用路径锁，避免核对基线时并发插入新任务。
    locked_path = await db.scalar(select(LearningPath.id).where(
        LearningPath.id == path.id,
        LearningPath.deleted_at.is_(None),
        LearningPath.owner_id == current_user["user_id"],
    ).with_for_update())
    if locked_path is None:
        raise HTTPException(status_code=409, detail="计划已变化，请刷新后重试")

    task = Task(**req.model_dump())
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return {"code": 0, "data": task, "message": "ok"}


@router.patch("/tasks/{task_id}/status")
async def update_task_status(
    task_id: uuid.UUID,
    req: UpdateStatusRequest,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    task = await _verify_task_ownership(task_id, current_user["user_id"], db)

    if req.expected_status is not None and req.expected_status != task.status:
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    allowed = Task.VALID_TRANSITIONS.get(task.status, set())
    if req.status not in allowed:
        raise HTTPException(
            status_code=400, detail=f"不能从 {task.status} 跳转到 {req.status}"
        )

    previous_status = task.status
    changed = await db.execute(
        update(Task).where(Task.id == task_id, Task.status == previous_status).values(
            status=req.status,
            completed_at=datetime.now(UTC) if req.status == "done" else None,
            updated_at=datetime.now(UTC),
        )
    )
    if changed.rowcount != 1:
        await db.rollback()
        raise HTTPException(status_code=409, detail="任务状态已变化，请刷新后重试")
    await db.commit()
    await db.refresh(task)
    return {"code": 0, "data": task, "message": "ok"}


@router.get("/paths/{path_id}/today")
async def next_task_for_path(
    path_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """只根据已保存的任务状态推荐下一项，不推断实际完成情况。"""
    return {"code": 0, "data": await describe_next_task(
        db, path_id, current_user["user_id"]), "message": "ok"}
