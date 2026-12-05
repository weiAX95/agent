"""T3 contract: a validated, unsaved learning plan draft."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


class PlanDraftRequest(BaseModel):
    goal: str = Field(default="", max_length=500)
    weeks: int | None = Field(default=None, ge=1, le=52)
    hours_per_week: int | None = Field(default=None, ge=1, le=80)
    background: str = Field(default="", max_length=1000)


class PlanTask(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=2, max_length=120)
    deliverable: str = Field(min_length=2, max_length=300)
    done_criteria: str = Field(min_length=2, max_length=300)


class PlanTopic(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=2, max_length=120)
    tasks: list[PlanTask] = Field(min_length=1, max_length=8)


class PlanDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=2, max_length=120)
    summary: str = Field(min_length=10, max_length=600)
    topics: list[PlanTopic] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def bounded_tasks(self):
        if sum(len(topic.tasks) for topic in self.topics) > 30:
            raise ValueError("草稿任务总数不能超过 30")
        return self


class PlanDraftResponse(BaseModel):
    status: Literal["needs_clarification", "draft"]
    questions: list[str] = Field(default_factory=list)
    draft: PlanDraft | None = None
