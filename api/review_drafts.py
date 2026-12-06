"""T6 调整草稿契约及生成结果的服务端核对。"""

import hashlib
import json
import uuid
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


ChangeField = Literal["title", "description", "deliverable", "done_criteria", "due_date"]


class ReviewDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    feedback: str = Field(min_length=5, max_length=2000)


class ReviewChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    task_id: uuid.UUID
    field: ChangeField
    before: str | None
    after: str | None
    reason: str = Field(min_length=5, max_length=300)


class ReviewProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    summary: str = Field(min_length=10, max_length=600)
    changes: list[ReviewChange] = Field(max_length=12)


class InvalidReviewProposal(ValueError):
    """模型给出不存在的任务、错误原值或不可保存的字段值。"""


def context_digest(context: dict) -> str:
    encoded = json.dumps(context, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def validate_review_proposal(proposal: ReviewProposal, context: dict) -> None:
    tasks = {task["id"]: task for topic in context["topics"] for task in topic["tasks"]}
    seen = set()
    for change in proposal.changes:
        key = (str(change.task_id), change.field)
        task = tasks.get(key[0])
        if task is None or key in seen or task[change.field] != change.before:
            raise InvalidReviewProposal("调整草稿引用了未知任务、重复字段或过期原值")
        seen.add(key)
        if change.after == change.before:
            raise InvalidReviewProposal("调整草稿没有实际变化")
        if change.field in {"title", "deliverable", "done_criteria"}:
            max_length = 120 if change.field == "title" else 300
            if change.after is None or len(change.after.strip()) < 2 or len(change.after) > max_length:
                raise InvalidReviewProposal("调整后的任务字段无效")
        elif change.field == "description":
            if change.after is not None and len(change.after) > 2000:
                raise InvalidReviewProposal("调整后的任务描述过长")
        elif change.after is not None:
            try:
                parsed = date.fromisoformat(change.after)
            except ValueError as exc:
                raise InvalidReviewProposal("调整后的日期无效") from exc
            if parsed.isoformat() != change.after:
                raise InvalidReviewProposal("调整后的日期格式无效")
