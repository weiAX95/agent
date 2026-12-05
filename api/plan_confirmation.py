"""把用户确认的草稿一次写入路径、主题、任务和幂等凭据。"""

import hashlib
import json
import uuid

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from api.models import LearningPath, PlanDraftConfirmation, Task, Topic
from api.plan_drafts import PlanDraft


class ConfirmPlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirmation_id: uuid.UUID
    expected_weeks: int = Field(ge=1, le=52)
    draft: PlanDraft


class ConfirmationConflict(ValueError):
    """同一确认 ID 已绑定另一份内容。"""


def _digest(request: ConfirmPlanRequest) -> str:
    content = {"expected_weeks": request.expected_weeks,
               "draft": request.draft.model_dump(mode="json")}
    encoded = json.dumps(content, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _path_query(owner_id: uuid.UUID):
    return select(LearningPath).where(
        LearningPath.owner_id == str(owner_id),
        LearningPath.deleted_at.is_(None),
    ).options(selectinload(LearningPath.topics).selectinload(Topic.tasks))


def serialize_saved_plan(path: LearningPath, confirmation_id: uuid.UUID) -> dict:
    """显式限定返回字段；列表和确认重放使用相同结构。"""
    topics = sorted(path.topics, key=lambda item: (item.order_index, str(item.id)))
    return {
        "confirmation_id": str(confirmation_id),
        "id": str(path.id),
        "title": path.title,
        "summary": path.description,
        "expected_weeks": path.expected_weeks,
        "status": path.status,
        "topics": [{
            "id": str(topic.id), "title": topic.title,
            "tasks": [{
                "id": str(task.id), "title": task.title,
                "deliverable": task.deliverable, "done_criteria": task.done_criteria,
                "status": task.status,
            } for task in sorted(topic.tasks, key=lambda item: (item.order_index, str(item.id)))],
        } for topic in topics],
    }


async def get_confirmation(db: AsyncSession, owner_id: uuid.UUID,
                           confirmation_id: uuid.UUID) -> tuple[PlanDraftConfirmation, LearningPath] | None:
    receipt = await db.scalar(select(PlanDraftConfirmation).where(
        PlanDraftConfirmation.owner_id == owner_id,
        PlanDraftConfirmation.confirmation_id == confirmation_id,
    ))
    if receipt is None:
        return None
    path = await db.scalar(_path_query(owner_id).where(LearningPath.id == receipt.path_id))
    if path is None:
        return None
    return receipt, path


async def confirm_plan(db: AsyncSession, owner_id: uuid.UUID,
                       request: ConfirmPlanRequest) -> tuple[dict, bool]:
    """重复确认返回同一路径；竞争只允许一个事务提交。"""
    digest = _digest(request)
    existing = await get_confirmation(db, owner_id, request.confirmation_id)
    if existing is not None:
        receipt, path = existing
        if receipt.draft_digest != digest:
            raise ConfirmationConflict("确认标识已用于另一份草稿")
        return serialize_saved_plan(path, receipt.confirmation_id), True

    path = LearningPath(id=uuid.uuid4(), owner_id=str(owner_id),
                        title=request.draft.title, description=request.draft.summary,
                        expected_weeks=request.expected_weeks)
    for topic_index, draft_topic in enumerate(request.draft.topics):
        topic = Topic(id=uuid.uuid4(), title=draft_topic.title, order_index=topic_index)
        for task_index, draft_task in enumerate(draft_topic.tasks):
            topic.tasks.append(Task(
                id=uuid.uuid4(), title=draft_task.title,
                deliverable=draft_task.deliverable,
                done_criteria=draft_task.done_criteria, order_index=task_index,
            ))
        path.topics.append(topic)
    receipt = PlanDraftConfirmation(
        id=uuid.uuid4(), owner_id=owner_id,
        confirmation_id=request.confirmation_id, draft_digest=digest,
        path_id=path.id,
    )
    try:
        # 唯一约束冲突只回滚 savepoint；另一请求提交后再按确认 ID 读取。
        async with db.begin_nested():
            db.add_all((path, receipt))
            await db.flush()
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await get_confirmation(db, owner_id, request.confirmation_id)
        if existing is None:
            raise
        winner, saved_path = existing
        if winner.draft_digest != digest:
            raise ConfirmationConflict("确认标识已用于另一份草稿")
        return serialize_saved_plan(saved_path, winner.confirmation_id), True
    except BaseException:
        await db.rollback()
        raise
    return serialize_saved_plan(path, receipt.confirmation_id), False


async def list_confirmed_plans(db: AsyncSession, owner_id: uuid.UUID,
                               limit: int) -> list[dict]:
    rows = (await db.execute(
        select(PlanDraftConfirmation, LearningPath)
        .join(LearningPath, LearningPath.id == PlanDraftConfirmation.path_id)
        .where(PlanDraftConfirmation.owner_id == owner_id,
               LearningPath.owner_id == str(owner_id),
               LearningPath.deleted_at.is_(None))
        .options(selectinload(LearningPath.topics).selectinload(Topic.tasks))
        .order_by(PlanDraftConfirmation.created_at.desc(), PlanDraftConfirmation.id.desc())
        .limit(limit)
    )).all()
    return [serialize_saved_plan(path, receipt.confirmation_id) for receipt, path in rows]
