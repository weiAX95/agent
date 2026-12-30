"""可信工具目录和用户权限。模型只提供业务参数，不传身份、权限或执行配置。"""

import json
import os
import uuid
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.agent.mcp_sandbox import StudyBudgetInput
from src.agent.tool_egress import ToolEgressError, https_target


class Args(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class PlanArgs(Args):
    path_id: str | None = Field(None, min_length=36, max_length=36)


class ProposalArgs(Args):
    task_id: str = Field(min_length=36, max_length=36)
    kind: Literal["progress", "result"]
    summary: str = Field(min_length=1, max_length=2000)


class ProgressArgs(Args):
    phase: Literal["理解问题", "查证资料", "权衡方案", "形成回答"] | None = None
    summary: str = Field(min_length=1, max_length=240)
    basis: str = Field("", max_length=240)
    next_step: str = Field("", max_length=240)


class QueryArgs(Args):
    query: str = Field(min_length=1, max_length=2048)


class WebQueryArgs(Args):
    query: str = Field(min_length=1, max_length=512)


class PageArgs(Args):
    url: str = Field(min_length=1, max_length=2048)


@dataclass(frozen=True, slots=True)
class Rule:
    schema: type[BaseModel]
    timeout: float
    max_bytes: int
    max_calls: int


# 只有这一份目录可增加权限。子图不继承读用户任务或申请写入的能力。
CHAT = {
    "report_progress": Rule(ProgressArgs, 2, 1024, 6),
    "read_today_tasks": Rule(PlanArgs, 5, 16384, 2),
    "read_plan_review": Rule(PlanArgs, 5, 32768, 2),
    "research": Rule(QueryArgs, 45, 49152, 2),
    "propose_task_progress": Rule(ProposalArgs, 5, 1024, 2),
    "mcp_study_budget": Rule(StudyBudgetInput, 5, 1024, 2),
}
RESEARCH = {
    "search_web": Rule(WebQueryArgs, 12, 16384, 4),
    "fetch_webpage": Rule(PageArgs, 12, 16384, 4),
    "search_knowledge_base": Rule(QueryArgs, 12, 49152, 4),
}
SCOPES = {"chat": CHAT, "research": RESEARCH,
          "knowledge": {"search_knowledge_base": RESEARCH["search_knowledge_base"]}}
TOOLS = frozenset(CHAT) | frozenset(RESEARCH)


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def load_permissions() -> dict[str, frozenset[str]]:
    """默认开放内置目录。显式配置后，未获分配的用户默认无权限。"""
    raw = os.getenv("GATEWAY_TOOL_PERMISSIONS_JSON")
    if raw is None:
        return {"*": TOOLS}
    try:
        entries = json.loads(raw, object_pairs_hook=_unique)
        if type(entries) is not dict:
            raise ValueError
        for key, values in entries.items():
            if key != "*" and str(uuid.UUID(key)) != key:
                raise ValueError
            if type(values) is not list or any(v not in TOOLS for v in values):
                raise ValueError
        return {key: frozenset(values) for key, values in entries.items()}
    except (TypeError, ValueError, RecursionError):
        raise ValueError("GATEWAY_TOOL_PERMISSIONS_JSON 格式无效或包含未注册的工具") from None


def permissions_for(owner: uuid.UUID) -> frozenset[str]:
    entries = load_permissions()
    return entries.get(str(owner), entries.get("*", frozenset()))


def valid_arguments(rule: Rule, args: dict) -> bool:
    # 校验原始调用，不能等框架忽略未知参数之后再检查。
    if type(args) is not dict:
        return False
    try:
        rule.schema.model_validate(args)
        for key, value in args.items():
            if isinstance(value, str):
                value.encode("utf-8")
                if "\x00" in value or (key in {"query", "summary"} and not value.strip()):
                    return False
                if key in {"task_id", "path_id"} and str(uuid.UUID(value)) != value:
                    return False
        if rule.schema is PageArgs:
            host, _ = https_target(args["url"])
            if host not in {v.strip().lower() for v in os.getenv("GATEWAY_WEB_ALLOWED_HOSTS", "").split(",")}:
                return False
        return True
    except (ValueError, TypeError, ToolEgressError):
        return False
