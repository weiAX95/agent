"""Initialize a new PostgreSQL database before the first API startup."""

import argparse
import os
from pathlib import Path

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import ArgumentError

from api.base import Base
from api.models import LearningPath, Task, Topic, User
from src.agent.checkpoint import CHECKPOINT_SETUP_LOCK_ID


ROOT = Path(__file__).resolve().parents[1]
BASE_TABLES = (User.__table__, LearningPath.__table__, Topic.__table__, Task.__table__)
# An explicit list keeps unrelated SQL files out of this first-install command.
MIGRATIONS = (
    "20261023_chat_history.sql",
    "20261027_chat_memory_status.sql",
    "20261027_chat_run_events.sql",
    "20261117_agent_runs.sql",
    "20261118_gateway_usage.sql",
    "20261120_gateway_call_price_snapshot.sql",
    "20261120_gateway_ledger_append_only.sql",
    "20261121_gateway_call_reconciliations.sql",
    "20261124_gateway_budget_reservations.sql",
    "20261204_gateway_nonchat_runs.sql",
    "20261204_plan_draft_confirmations.sql",
    "20261205_task_progress_entries.sql",
    "20261206_plan_review_confirmations.sql",
    "20261224_gateway_run_admissions.sql",
    "20261226_gateway_tool_safety.sql",
    "20261231_gateway_stream_events.sql",
)


def initialize(conn: Connection, expected_database: str, *, apply: bool) -> None:
    """Keep the empty-database check and all DDL in the caller's transaction."""
    if not expected_database or expected_database in {"postgres", "template0", "template1"}:
        raise ValueError("请指定项目专用的新库名")
    if conn.scalar(text("SELECT current_database()")) != expected_database:
        raise ValueError("实际库名与 --database 不一致")
    conn.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
    conn.exec_driver_sql("SET LOCAL search_path = public")
    conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": CHECKPOINT_SETUP_LOCK_ID})
    # Reject other user schemas too. Some legacy migrations look up constraints by name.
    if conn.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM pg_namespace n
            WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'
              AND (n.nspname <> 'public' OR EXISTS (
                  SELECT 1 FROM pg_depend d
                  WHERE d.refclassid = 'pg_namespace'::regclass AND d.refobjid = n.oid
              ))
        ) OR EXISTS (SELECT 1 FROM pg_largeobject_metadata)
    """)):
        raise ValueError("目标库非空，已有库请按版本迁移")
    if conn.scalar(text("SELECT current_schema()")) != "public":
        raise ValueError("需要可用的 public schema")
    if not apply:
        return
    Base.metadata.create_all(conn, tables=BASE_TABLES, checkfirst=False)
    # Preserve DO blocks, functions and format('%I') literally. The outer transaction
    # rolls back both the base tables and every migration if any statement fails.
    with conn.connection.driver_connection.cursor() as cursor:
        for name in MIGRATIONS:
            cursor.execute((ROOT / "migrations" / name).read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description="检查或初始化 PostgreSQL 专用空库")
    parser.add_argument("--database", required=True, help="必须与 DATABASE_URL 和实际连接的库名一致")
    parser.add_argument("--apply", action="store_true", help="在一个事务中建表并执行初始迁移")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    if not os.environ.get("DATABASE_URL"):
        parser.error("DATABASE_URL 未配置")
    try:
        url = make_url(os.environ["DATABASE_URL"])
    except (ArgumentError, ValueError):
        parser.error("DATABASE_URL 格式无效")
    if url.get_backend_name() != "postgresql" or url.database != args.database:
        parser.error("需要与 --database 库名一致的 PostgreSQL DATABASE_URL")
    engine = create_engine(url.set(drivername="postgresql+psycopg"))
    try:
        with engine.begin() as conn:
            initialize(conn, args.database, apply=args.apply)
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        engine.dispose()
    if args.apply:
        print(f"{args.database} 已初始化，执行 {len(MIGRATIONS)} 份迁移。请启动 API 完成其余建表。")
    else:
        print(f"{args.database} 通过空库检查，未写入。使用 --apply 初始化。")


if __name__ == "__main__":
    main()
