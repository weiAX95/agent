"""计划复盘的只读事实接口。"""

import uuid
import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.budget_storage import BudgetNotConfigured
from api.db import get_db
from api.gateway_errors import GATEWAY_ERROR_MESSAGES
from api.plan_draft_run import PlanDraftRunStateError, generate_metered_plan_draft
from api.plan_review import review_context
from api.review_confirmation import (
    ConfirmReviewRequest, ReviewConfirmConflict, confirm_review,
    get_review_confirmation,
)
from api.redis_admission import AdmissionDenied, AdmissionUnavailable
from api.review_drafts import (
    InvalidReviewProposal, ReviewDraftRequest, context_digest, validate_review_proposal,
)
from api.routers.sessions import owner_id
from src.agent.budget_policy import BudgetExceeded
from src.agent.review_draft import generate_review_proposal

router = APIRouter(prefix="/api/paths", tags=["plan-reviews"])
logger = logging.getLogger(__name__)


@router.get("/{path_id}/review-context")
async def get_review_context(
    path_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return {"code": 0, "data": await review_context(
        db, path_id, current_user["user_id"],
    ), "message": "ok"}


@router.post("/{path_id}/review-drafts")
async def create_review_draft(
    path_id: uuid.UUID,
    request: ReviewDraftRequest,
    http_request: Request,
    response: Response,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    context = await review_context(db, path_id, current_user["user_id"])

    def generate(input_data):
        proposal = generate_review_proposal(input_data)
        validate_review_proposal(proposal, input_data[0])
        return proposal

    run_headers = {}

    def on_run_started(run_id):
        run_headers["X-Run-ID"] = str(run_id)

    try:
        proposal, run_id = await generate_metered_plan_draft(
            db, owner_id(current_user), (context, request.feedback), generate,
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
        raise HTTPException(503, "复盘草稿执行状态待核对，请勿直接重复生成。", headers=run_headers) from exc
    except InvalidReviewProposal as exc:
        raise HTTPException(502, "调整草稿与当前任务不一致，请重试。", headers=run_headers) from exc
    except Exception as exc:
        logger.exception("Review draft generation failed for path=%s", path_id)
        raise HTTPException(502, "调整草稿生成失败，请稍后重试。", headers=run_headers) from exc
    response.headers["X-Run-ID"] = str(run_id)
    if not proposal.changes:
        return {"code": 0, "data": {"status": "needs_clarification",
                                    "questions": [proposal.summary]}, "message": "ok"}
    return {"code": 0, "data": {"status": "draft", "draft": {
        "path_id": str(path_id), "base_digest": context_digest(context),
        "feedback": request.feedback, **proposal.model_dump(mode="json"),
    }}, "message": "ok"}


@router.post("/{path_id}/review-drafts/confirm")
async def confirm_review_draft(
    path_id: uuid.UUID,
    request: ConfirmReviewRequest,
    response: Response,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        saved, replayed = await confirm_review(db, owner_id(current_user), path_id, request)
    except ReviewConfirmConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Review confirmation outcome needs review; confirmation_id=%s",
                         request.confirmation_id)
        raise HTTPException(503, "保存状态待核对，请使用原确认标识查询结果。") from exc
    response.status_code = 200 if replayed else 201
    return {"code": 0, "data": {"confirmation_id": str(request.confirmation_id),
                                 "review": saved, "replayed": replayed}, "message": "ok"}


@router.get("/{path_id}/review-drafts/confirmations/{confirmation_id}")
async def review_confirmation_result(
    path_id: uuid.UUID,
    confirmation_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    receipt = await get_review_confirmation(
        db, owner_id(current_user), path_id, confirmation_id,
    )
    if receipt is None:
        raise HTTPException(404, "确认记录不存在")
    return {"code": 0, "data": {"confirmation_id": str(confirmation_id),
                                 "review": receipt.result_snapshot}, "message": "ok"}
