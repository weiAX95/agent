"""Clarify a learning goal or generate an unsaved draft."""

import logging
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.budget_storage import BudgetNotConfigured
from api.db import get_db
from api.gateway_errors import GATEWAY_ERROR_MESSAGES
from api.plan_draft_run import PlanDraftRunStateError, generate_metered_plan_draft
from api.plan_drafts import PlanDraftRequest, PlanDraftResponse
from api.redis_admission import AdmissionDenied, AdmissionUnavailable
from api.routers.sessions import owner_id
from src.agent.plan_draft import generate_plan_draft
from src.agent.budget_policy import BudgetExceeded

router = APIRouter(prefix="/api/plan-drafts", tags=["plan-drafts"])
logger = logging.getLogger(__name__)


@router.post("", response_model=PlanDraftResponse)
async def create_plan_draft(
    request: PlanDraftRequest,
    http_request: Request,
    response: Response,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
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
    owner = owner_id(current_user)
    run_headers = {}

    def on_run_started(run_id):
        run_headers["X-Run-ID"] = str(run_id)

    try:
        draft, run_id = await generate_metered_plan_draft(
            db, owner, request, generate_plan_draft,
            getattr(http_request.app.state, "gateway_admission", None),
            http_request.scope.get("gateway_trace_id"),
            on_run_started,
        )
    except (AdmissionDenied, AdmissionUnavailable, BudgetExceeded,
            BudgetNotConfigured) as exc:
        code = exc.code
        status = 429 if code in {"GATEWAY_RPM_EXCEEDED", "GATEWAY_CONCURRENCY_EXCEEDED",
                                 "GATEWAY_BUDGET_EXCEEDED"} else 503
        raise HTTPException(status, {"code": code, "message": GATEWAY_ERROR_MESSAGES[code]}, headers=run_headers) from exc
    except PlanDraftRunStateError as exc:
        raise HTTPException(503, "草稿执行状态待核对，请勿直接重复生成。", headers=run_headers) from exc
    except Exception as exc:
        logger.exception("Plan draft generation failed for user=%s", current_user["user_id"])
        raise HTTPException(502, "计划草稿生成失败，请稍后重试", headers=run_headers) from exc
    response.headers["X-Run-ID"] = str(run_id)
    return PlanDraftResponse(status="draft", draft=draft)
