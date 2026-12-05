"""计划复盘的只读事实接口。"""

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.db import get_db
from api.plan_review import review_context

router = APIRouter(prefix="/api/paths", tags=["plan-reviews"])


@router.get("/{path_id}/review-context")
async def get_review_context(
    path_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return {"code": 0, "data": await review_context(
        db, path_id, current_user["user_id"],
    ), "message": "ok"}
