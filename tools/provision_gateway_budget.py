"""人工准备用户 UTC 日预算；默认预览，应用时不修改已有账户额度。"""

import argparse
import asyncio
import json
import os
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.budget_accounts import provision_budget_account
from api.models import GatewayBudgetAccount
from src.agent.budget_policy import BudgetSnapshot, validate_amount


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="预览或创建一个用户的 UTC 日预算账户")
    parser.add_argument("--owner-id", type=uuid.UUID, required=True)
    parser.add_argument("--currency", required=True)
    parser.add_argument("--date", type=date.fromisoformat,
                        default=datetime.now(UTC).date())
    parser.add_argument("--limit", required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        args.limit = validate_amount(Decimal(args.limit), positive=True)
        BudgetSnapshot(args.currency, args.limit, Decimal(0), Decimal(0))
    except (InvalidOperation, ValueError, TypeError) as exc:
        parser.error(str(exc))
    return args


async def run_command(engine, args) -> dict:
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        if args.apply:
            account = await provision_budget_account(
                db, args.owner_id, args.currency, args.date, args.limit,
            )
            await db.commit()
            return {"mode": "apply", "account_id": str(account.id),
                    "owner_id": str(args.owner_id), "currency": account.currency,
                    "date": account.budget_date.isoformat(),
                    "limit": str(account.limit_amount)}
        account = await db.scalar(select(GatewayBudgetAccount).where(
            GatewayBudgetAccount.owner_id == args.owner_id,
            GatewayBudgetAccount.currency == args.currency,
            GatewayBudgetAccount.budget_date == args.date,
        ))
        return {"mode": "preview", "action": "create" if account is None else
                "unchanged" if account.limit_amount == args.limit else "conflict",
                "owner_id": str(args.owner_id), "currency": args.currency,
                "date": args.date.isoformat(), "limit": str(args.limit)}


async def main():
    args = parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL 未配置")
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        print(json.dumps(await run_command(engine, args), ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
