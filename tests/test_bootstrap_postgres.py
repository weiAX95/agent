"""Exercise the fresh-install path only in a dedicated empty PostgreSQL test database."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from tools import bootstrap_database as bootstrap


TEST_URL = os.getenv("BOOTSTRAP_TEST_POSTGRES_URL")
DB_NAME = "agent_bootstrap_test"


class BootstrapCommandTests(unittest.TestCase):
    def test_migrations_include_every_dated_sql_file_in_order(self):
        files = (bootstrap.ROOT / "migrations").glob("[0-9]*_*.sql")
        self.assertEqual(list(bootstrap.MIGRATIONS), sorted(p.name for p in files))

    def test_invalid_url_never_echoes_credential_fragments(self):
        invalid = "postgresql+asyncpg://u:p@localhost:private-fragment/" + DB_NAME
        result = subprocess.run(
            [sys.executable, "-m", "tools.bootstrap_database", "--database", DB_NAME],
            cwd=bootstrap.ROOT, env={**os.environ, "DATABASE_URL": invalid},
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("private-fragment", result.stderr + result.stdout)
        self.assertNotIn("Traceback", result.stderr)


@unittest.skipUnless(TEST_URL, "set BOOTSTRAP_TEST_POSTGRES_URL to a new agent_bootstrap_test database")
class BootstrapPostgresTests(unittest.TestCase):
    def setUp(self):
        url = make_url(TEST_URL)
        if url.get_backend_name() != "postgresql" or url.database != DB_NAME:
            self.fail("Only agent_bootstrap_test is allowed")
        self.engine = create_engine(url.set(drivername="postgresql+psycopg"))
        self.addCleanup(self.engine.dispose)
        self.conn = self.engine.connect()
        self.addCleanup(self.conn.close)  # Roll back all test DDL, including successful probes.
        self.assertEqual(self.conn.scalar(text("SELECT current_database()")), DB_NAME)
        self.assertEqual(inspect(self.conn).get_table_names(schema="public"), [])

    def test_preview_and_wrong_target_do_not_create_objects(self):
        bootstrap.initialize(self.conn, DB_NAME, apply=False)
        with self.assertRaisesRegex(ValueError, "库名"):
            bootstrap.initialize(self.conn, "another_db", apply=True)
        self.assertEqual(inspect(self.conn).get_table_names(schema="public"), [])

    def test_foreign_schema_blocks_initialization(self):
        self.conn.exec_driver_sql("CREATE SCHEMA existing")
        self.conn.exec_driver_sql("CREATE TABLE existing.data (value int)")
        self.conn.exec_driver_sql("INSERT INTO existing.data VALUES (42)")
        with self.assertRaisesRegex(ValueError, "非空"):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)
        self.assertEqual(self.conn.scalar(text("SELECT value FROM existing.data")), 42)
        self.assertEqual(inspect(self.conn).get_table_names(schema="public"), [])

    def test_large_object_without_tables_blocks_initialization(self):
        self.conn.exec_driver_sql("SELECT lo_create(0)")
        with self.assertRaisesRegex(ValueError, "非空"):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)
        self.assertEqual(inspect(self.conn).get_table_names(schema="public"), [])

    def test_migration_failure_rolls_back_base_and_earlier_sql(self):
        original = bootstrap.Path.read_text

        def fail_during_run(path, *args, **kwargs):
            if path.name == "20261118_gateway_usage.sql":
                self.assertTrue(inspect(self.conn).has_table("agent_runs", schema="public"))
                raise OSError("injected migration read failure")
            return original(path, *args, **kwargs)

        with self.assertRaisesRegex(OSError, "injected"), self.conn.begin_nested(), \
                patch.object(bootstrap.Path, "read_text", fail_during_run):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)
        self.assertEqual(inspect(self.conn).get_table_names(schema="public"), [])

    def test_fresh_schema_enforces_ledger_and_rejects_reinitialization(self):
        bootstrap.initialize(self.conn, DB_NAME, apply=True)
        profiles = {c["name"]: c for c in inspect(self.conn).get_columns("chat_messages")}
        self.assertFalse(profiles["model_profile"]["nullable"])
        self.assertIn("default", profiles["model_profile"]["default"])
        # 部署任务重试同一份升级脚本时，事件表和过期索引必须保持可用。
        self.conn.exec_driver_sql((bootstrap.ROOT / "migrations" /
                                   "20261231_gateway_stream_events.sql").read_text(encoding="utf-8"))
        schema = inspect(self.conn)
        self.assertEqual(len(schema.get_table_names(schema="public")), 23)
        self.assertIn("ix_chat_stream_events_expiry",
                      {i["name"] for i in schema.get_indexes("chat_stream_events")})
        self.assertEqual(schema.get_pk_constraint("chat_stream_events")["constrained_columns"],
                         ["message_id", "sequence"])
        self.assertIn("ck_chat_stream_event_kind",
                      {c["name"] for c in schema.get_check_constraints("chat_stream_events")})
        self.assertEqual(schema.get_pk_constraint("gateway_run_admissions")["constrained_columns"],
                         ["run_id"])
        self.assertEqual({tuple(i["column_names"]) for i in schema.get_indexes("gateway_run_admissions")},
                         {("owner_id", "admitted_at"), ("owner_id", "lease_until")})
        columns = {c["name"]: c for c in schema.get_columns("agent_runs")}
        self.assertTrue(columns["session_id"]["nullable"])
        self.assertTrue(columns["assistant_message_id"]["nullable"])
        self.assertFalse(columns["run_kind"]["nullable"])
        self.assertIn("ck_agent_runs_kind_refs", {c["name"] for c in schema.get_check_constraints("agent_runs")})
        self.assertIn("price_version_id", {c["name"] for c in schema.get_columns("gateway_model_calls")})
        sources = next(c for c in schema.get_columns("chat_run_events") if c["name"] == "sources")
        self.assertIn("[]", sources["default"])
        triggers = self.conn.scalars(text(
            "SELECT tgname FROM pg_trigger WHERE NOT tgisinternal AND tgenabled = 'O'"
        ))
        self.assertEqual(set(triggers), {
            "tool_audit_append_only", "tool_decision_once",
            "gateway_price_append_only", "gateway_usage_append_only", "gateway_call_reconciliation_append_only",
        })
        with self.assertRaisesRegex(ValueError, "非空"):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)

    def test_admission_migration_backfills_only_live_windows_and_preserves_existing_rows(self):
        # 用迁移前的库模拟升级。所有数据随本用例的事务一起回滚。
        migration = "20261224_gateway_run_admissions.sql"
        with patch.object(bootstrap, "MIGRATIONS", bootstrap.MIGRATIONS[:bootstrap.MIGRATIONS.index(migration)]):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)
        owner, account = uuid4(), uuid4()
        self.conn.execute(text("""
            INSERT INTO users (id, username, hashed_password, is_active)
            VALUES (:owner, 'admission-upgrade', 'unused', true)
        """), {"owner": owner})
        self.conn.execute(text("""
            INSERT INTO gateway_budget_accounts (id, owner_id, currency, budget_date, limit_amount)
            VALUES (:account, :owner, 'USD', current_date, 100)
        """), {"account": account, "owner": owner})

        def add_reservation(status, age):
            run = uuid4()
            self.conn.execute(text("""
                INSERT INTO agent_runs (id, owner_id, request_id, run_kind, status, max_steps,
                                        recovery_required, deadline_at)
                VALUES (:run, :owner, :request, 'plan_draft', :status, 1, :recovery,
                        now() + interval '1200 seconds' - :age * interval '1 second')
            """), {"run": run, "owner": owner, "request": uuid4(), "status": status,
                   "recovery": status == "running", "age": age})
            self.conn.execute(text("""
                INSERT INTO gateway_budget_reservations
                    (id, run_id, account_id, reserved_amount, status, confirmed_cost, created_at)
                VALUES (:id, :run, :account, 1, :status, :cost, now() - :age * interval '1 second')
            """), {"id": uuid4(), "run": run, "account": account, "age": age,
                   "status": "settled" if status == "succeeded" else "reserved",
                   "cost": 0 if status == "succeeded" else None})
            return run

        recent = add_reservation("succeeded", 5)
        active = add_reservation("running", 90)
        add_reservation("succeeded", 90)
        add_reservation("running", 4000)
        sql = (bootstrap.ROOT / "migrations" / migration).read_text(encoding="utf-8")
        self.conn.exec_driver_sql(sql)
        rows = self.conn.execute(text("""
            SELECT run_id, owner_id, lease_until - admitted_at AS duration
            FROM gateway_run_admissions
        """)).all()
        self.assertEqual({row.run_id for row in rows}, {recent, active})
        self.assertTrue(all(row.owner_id == owner for row in rows))
        durations = {row.run_id: row.duration for row in rows}
        self.assertIsNone(durations[recent])
        self.assertEqual(durations[active].total_seconds(), 3660)

        with self.assertRaises(IntegrityError), self.conn.begin_nested():
            self.conn.exec_driver_sql("UPDATE gateway_run_admissions SET lease_until = admitted_at")
        self.conn.exec_driver_sql("UPDATE gateway_run_admissions SET lease_until = NULL")
        self.conn.exec_driver_sql(sql)
        self.assertEqual(self.conn.exec_driver_sql(
            "SELECT count(*) FROM gateway_run_admissions WHERE lease_until IS NULL"
        ).scalar_one(), 2)
