"""Clarify a learning goal or generate an unsaved draft."""

import logging
from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from api.auth import get_current_user
from api.plan_drafts import PlanDraftRequest, PlanDraftResponse
from src.agent.plan_draft import generate_plan_draft

router = APIRouter(prefix="/api/plan-drafts", tags=["plan-drafts"])
logger = logging.getLogger(__name__)


@router.post("", response_model=PlanDraftResponse)
async def create_plan_draft(
    request: PlanDraftRequest,
    current_user: dict = Depends(get_current_user),
):
    questions = []
    if not request.goal.strip():
        questions.append("你想达成什么具体目标？")
    if request.weeks is None:
        questions.append("计划持续多少周？")
    if request.hours_per_week is None:
        questions.append("每周能投入多少小时？")
    if questions:
        return PlanDraftResponse(status="needs_clarification", questions=questions)
    try:
        draft = await run_in_threadpool(generate_plan_draft, request)
    except Exception as exc:
        logger.exception("Plan draft generation failed for user=%s", current_user["user_id"])
        raise HTTPException(502, "计划草稿生成失败，请稍后重试") from exc
    return PlanDraftResponse(status="draft", draft=draft)
