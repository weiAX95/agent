"""确认复盘调整：校验基线、原子写入任务与永久回执。"""

import hashlib
import json
import uuid
from datetime import UTC, date, datetime

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.models import LearningPath, PlanReviewConfirmation, Task, Topic
from api.plan_review import review_context
from api.review_drafts import (
    InvalidReviewProposal, ReviewChange, ReviewProposal, context_digest,
    validate_review_proposal,
)


class ReviewDraft(ReviewProposal):
    path_id: uuid.UUID
    base_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    feedback: str = Field(min_length=5, max_length=2000)
    changes: list[ReviewChange] = Field(min_length=1, max_length=12)


class ConfirmReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: uuid.UUID
    draft: ReviewDraft


class ReviewConfirmConflict(ValueError):
    """确认 ID 已用于其他草稿，或计划事实已改变。"""


def _draft_digest(request: ConfirmReviewRequest) -> str:
    encoded = json.dumps(request.draft.model_dump(mode="json"),
                         ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


async def get_review_confirmation(
    db: AsyncSession, owner_id: uuid.UUID, path_id: uuid.UUID,
    confirmation_id: uuid.UUID,
) -> PlanReviewConfirmation | None:
    return await db.scalar(select(PlanReviewConfirmation).where(
        PlanReviewConfirmation.owner_id == owner_id,
        PlanReviewConfirmation.path_id == path_id,
        PlanReviewConfirmation.confirmation_id == confirmation_id,
    ))


async def confirm_review(
    db: AsyncSession, owner_id: uuid.UUID, path_id: uuid.UUID,
    request: ConfirmReviewRequest,
) -> tuple[dict, bool]:
    if request.draft.path_id != path_id:
        raise ReviewConfirmConflict("草稿不属于此计划")
    digest = _draft_digest(request)
    existing = await get_review_confirmation(db, owner_id, path_id, request.confirmation_id)
    if existing is not None:
        if existing.draft_digest != digest:
            raise ReviewConfirmConflict("确认标识已用于另一份草稿")
        return existing.result_snapshot, True

    path = await db.scalar(select(LearningPath).where(
        LearningPath.id == path_id, LearningPath.deleted_at.is_(None),
    ).with_for_update())
    if path is None:
        raise HTTPException(404, "计划不存在")
    if path.owner_id != str(owner_id):
        raise HTTPException(403, "无权访问此计划")

    # 并发确认在同一路径锁后必须再次查回执；状态更新也会被任务行锁串行化。
    existing = await get_review_confirmation(db, owner_id, path_id, request.confirmation_id)
    if existing is not None:
        if existing.draft_digest != digest:
            raise ReviewConfirmConflict("确认标识已用于另一份草稿")
        return existing.result_snapshot, True
    locked_tasks = (await db.scalars(
        select(Task).join(Topic, Task.topic_id == Topic.id)
        .where(Topic.path_id == path_id)
        .order_by(Task.id)
        .with_for_update()
    )).all()
    context = await review_context(db, path_id, str(owner_id))
    if context_digest(context) != request.draft.base_digest:
        raise ReviewConfirmConflict("计划或任务记录已变化，请重新生成调整草稿")
    try:
        validate_review_proposal(request.draft, context)
    except InvalidReviewProposal as exc:
        raise ReviewConfirmConflict("调整草稿与当前任务不一致") from exc

    tasks = {task.id: task for task in locked_tasks}
    now = datetime.now(UTC)
    for change in request.draft.changes:
        task = tasks[change.task_id]
        value = (date.fromisoformat(change.after) if change.field == "due_date" and change.after
                 else change.after)
        setattr(task, change.field, value)
        task.updated_at = now
    path.updated_at = now
    try:
        await db.flush()
        saved = {"plan": await review_context(db, path_id, str(owner_id)),
                 "summary": request.draft.summary,
                 "changes": [change.model_dump(mode="json") for change in request.draft.changes]}
        db.add(PlanReviewConfirmation(
            id=uuid.uuid4(), owner_id=owner_id, path_id=path_id,
            confirmation_id=request.confirmation_id,
            draft_digest=digest, result_snapshot=saved,
        ))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await get_review_confirmation(db, owner_id, path_id, request.confirmation_id)
        if existing is None:
            raise
        if existing.draft_digest != digest:
            raise ReviewConfirmConflict("确认标识已用于另一份草稿")
        return existing.result_snapshot, True
    except BaseException:
        await db.rollback()
        raise
    return saved, False
