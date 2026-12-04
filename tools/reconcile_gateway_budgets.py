"""M4 预算对账工作进程；默认预览，--apply 可单次执行或持续巡检。"""

import argparse
import asyncio
import json
import os
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.budget_reconciliation import reconcile_budget_batch


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="按物理调用账本对终态 Run 预算进行对账")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--interval-seconds", type=int, default=60)
    args = parser.parse_args(argv)
    if args.watch and not args.apply:
        parser.error("--watch 必须同时指定 --apply")
    if not 1 <= args.limit <= 1000 or not 1 <= args.interval_seconds <= 3600:
        parser.error("批次大小或巡检间隔无效")
    return args


async def run_command(engine, args) -> dict:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cursor: uuid.UUID | None = None
    while True:
        result = await reconcile_budget_batch(sessions, args.limit, cursor, args.apply)
        output = {
            "mode": "apply" if args.apply else "preview",
            "scanned": result.scanned,
            "settled": result.settled,
            "pending": result.pending,
            "failed_run_ids": [str(item) for item in result.failed_run_ids],
            "next_cursor": str(result.next_cursor) if result.next_cursor else None,
        }
        if not args.watch:
            return output
        # 一轮扫完后从头开始；执行与分页无进程内真相，重启可安全重扫。
        cursor = result.next_cursor
        print(json.dumps(output, ensure_ascii=False), flush=True)
        if cursor is None:
            await asyncio.sleep(args.interval_seconds)


async def main():
    args = parse_args()
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL 未配置")
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        output = await run_command(engine, args)
        print(json.dumps(output, ensure_ascii=False))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
