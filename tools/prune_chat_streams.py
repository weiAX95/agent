"""分批回收过期 SSE 增量。默认只读，不改聊天消息、审计、账本和检查点。"""

import argparse
import asyncio
import json
import os
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.models import ChatMessage, ChatStreamEvent
from api.stream_journal import REPLAY_WINDOW


async def prune(db, *, apply=False, limit=100, now=None):
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("每批消息数须为 1–1000")
    cutoff = (now or datetime.now(UTC)) - REPLAY_WINDOW
    meta = ChatStreamEvent
    query = (select(meta.message_id).join(ChatMessage, meta.message_id == ChatMessage.id)
             .where(meta.sequence == 0, meta.created_at <= cutoff,
                    ChatMessage.role == "assistant", ChatMessage.status != "streaming")
             .order_by(meta.created_at, meta.message_id).limit(limit))
    if apply:
        query = query.with_for_update(of=meta, skip_locked=True)
    ids = (await db.scalars(query)).all()
    if apply and ids:
        # 整个消息的 scope 和事件必须在同一个事务内失效，不能留下部分可续传记录。
        await db.execute(delete(meta).where(meta.message_id.in_(ids)))
    return {"mode": "apply" if apply else "preview", "message_count": len(ids)}


async def main():
    parser = argparse.ArgumentParser(description="检查或清除超过 24 小时且已经终止的聊天增量")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("每批消息数须为 1–1000")
    if not os.environ.get("DATABASE_URL"):
        parser.error("DATABASE_URL 未配置")
    engine = create_async_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        async with async_sessionmaker(engine).begin() as db:
            result = await prune(db, apply=args.apply, limit=args.limit)
        print(json.dumps(result))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
