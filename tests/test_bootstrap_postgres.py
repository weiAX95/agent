"""Exercise the fresh-install path only in a dedicated empty PostgreSQL test database."""

import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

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
        schema = inspect(self.conn)
        self.assertEqual(len(schema.get_table_names(schema="public")), 19)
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
            "gateway_price_append_only", "gateway_usage_append_only", "gateway_call_reconciliation_append_only",
        })
        with self.assertRaisesRegex(ValueError, "非空"):
            bootstrap.initialize(self.conn, DB_NAME, apply=True)
