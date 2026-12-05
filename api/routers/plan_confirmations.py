"""已确认计划的写入、重放查询和刷新后读取。"""

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.db import get_db
from api.plan_confirmation import (
    ConfirmationConflict, ConfirmPlanRequest, confirm_plan, get_confirmation,
    list_confirmed_plans, serialize_saved_plan,
)
from api.routers.sessions import owner_id

router = APIRouter(prefix="/api/plan-drafts", tags=["plan-drafts"])
logger = logging.getLogger(__name__)


@router.post("/confirm")
async def confirm_plan_draft(
    request: ConfirmPlanRequest,
    response: Response,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    owner = owner_id(current_user)
    try:
        plan, replayed = await confirm_plan(db, owner, request)
    except ConfirmationConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        logger.exception("Plan confirmation outcome needs review; confirmation_id=%s",
                         request.confirmation_id)
        raise HTTPException(503, "保存状态待核对，请使用原确认标识查询结果。") from exc
    response.status_code = 200 if replayed else 201
    return {"code": 0, "data": {"plan": plan, "replayed": replayed}, "message": "ok"}


@router.get("/saved")
async def saved_plans(
    limit: int = Query(default=20, ge=1, le=50),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return {"code": 0, "data": {"items": await list_confirmed_plans(
        db, owner_id(current_user), limit,
    )}, "message": "ok"}


@router.get("/confirmations/{confirmation_id}")
async def confirmation_result(
    confirmation_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    found = await get_confirmation(db, owner_id(current_user), confirmation_id)
    if found is None:
        raise HTTPException(404, "确认记录不存在")
    receipt, path = found
    return {"code": 0, "data": {"plan": serialize_saved_plan(path, receipt.confirmation_id)},
            "message": "ok"}
