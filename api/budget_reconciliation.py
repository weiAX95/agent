"""按稳定游标扫描终态 Run，恢复漏结算预留并吸收迟到费用修正。"""

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.budget_storage import settle_run_budget_from_usage
from api.models import AgentRun, GatewayBudgetReservation
from src.agent.run_policy import RunStatus


TERMINAL_STATUSES = (
    RunStatus.SUCCEEDED, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.TIMED_OUT,
)
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BudgetCandidate:
    reservation_id: uuid.UUID
    run_id: uuid.UUID
    owner_id: uuid.UUID


@dataclass(frozen=True)
class BudgetBatchResult:
    scanned: int
    settled: int
    pending: int
    failed_run_ids: tuple[uuid.UUID, ...]
    next_cursor: uuid.UUID | None


async def list_budget_candidates(
    db: AsyncSession, limit: int = 100,
    after_reservation_id: uuid.UUID | None = None,
) -> list[BudgetCandidate]:
    """只返回终态 Run；已结算记录也重算，以发现迟到回执的更正。"""
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("对账批次大小必须在 1 到 1000 之间")
    if after_reservation_id is not None and not isinstance(after_reservation_id, uuid.UUID):
        raise ValueError("对账游标必须是预留 UUID")
    query = (select(GatewayBudgetReservation.id, GatewayBudgetReservation.run_id,
                    AgentRun.owner_id)
             .join(AgentRun, AgentRun.id == GatewayBudgetReservation.run_id)
             .where(AgentRun.status.in_(TERMINAL_STATUSES))
             .order_by(GatewayBudgetReservation.id)
             .limit(limit))
    if after_reservation_id is not None:
        query = query.where(GatewayBudgetReservation.id > after_reservation_id)
    rows = (await db.execute(query)).all()
    return [BudgetCandidate(*row) for row in rows]


async def reconcile_budget_batch(
    sessions: async_sessionmaker[AsyncSession], limit: int = 100,
    after_reservation_id: uuid.UUID | None = None,
    apply: bool = False,
) -> BudgetBatchResult:
    """每条 Run 独立提交，单条坏账不会回滚其他已确认费用。"""
    async with sessions() as db:
        candidates = await list_budget_candidates(db, limit, after_reservation_id)
    settled = pending = 0
    failed = []
    if apply:
        for candidate in candidates:
            async with sessions() as db:
                try:
                    reservation = await settle_run_budget_from_usage(
                        db, candidate.run_id, candidate.owner_id,
                    )
                    await db.commit()
                    if reservation.status == "settled":
                        settled += 1
                    else:
                        pending += 1
                except Exception:
                    await db.rollback()
                    logger.exception("Gateway budget reconciliation failed; run_id=%s",
                                     candidate.run_id)
                    failed.append(candidate.run_id)
    return BudgetBatchResult(
        scanned=len(candidates), settled=settled, pending=pending,
        failed_run_ids=tuple(failed),
        next_cursor=(candidates[-1].reservation_id if len(candidates) == limit else None),
    )
