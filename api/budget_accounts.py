"""M4 每日预算账户的显式建账；已存在账户绝不重置历史花费。"""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models import GatewayBudgetAccount, User
from src.agent.budget_policy import BudgetSnapshot, validate_amount


async def provision_budget_account(
    db: AsyncSession, owner_id: uuid.UUID, currency: str,
    budget_date: date, limit_amount: Decimal,
) -> GatewayBudgetAccount:
    """锁定用户后建账；重复请求只在额度完全相同时返回原账户。"""
    if not isinstance(owner_id, uuid.UUID):
        raise ValueError("预算归属必须是用户 UUID")
    if not isinstance(budget_date, date) or isinstance(budget_date, datetime):
        raise ValueError("预算日期必须是 UTC 日期")
    if not isinstance(currency, str):
        raise ValueError("预算币种无效")
    validate_amount(limit_amount, positive=True)
    BudgetSnapshot(currency, limit_amount, Decimal(0), Decimal(0))
    user = await db.scalar(select(User).where(User.id == owner_id).with_for_update())
    if user is None or not user.is_active:
        raise ValueError("预算用户不存在或不可用")
    existing = await db.scalar(select(GatewayBudgetAccount).where(
        GatewayBudgetAccount.owner_id == owner_id,
        GatewayBudgetAccount.currency == currency,
        GatewayBudgetAccount.budget_date == budget_date,
    ).with_for_update())
    if existing is not None:
        if existing.limit_amount != limit_amount:
            raise ValueError("预算账户已有不同额度，不允许隐式覆盖")
        return existing
    account = GatewayBudgetAccount(
        id=uuid.uuid4(), owner_id=owner_id, currency=currency,
        budget_date=budget_date, limit_amount=limit_amount,
    )
    db.add(account)
    await db.flush()
    return account
