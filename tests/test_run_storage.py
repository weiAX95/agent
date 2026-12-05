"""M2 第一段：用真实 SQL 条件更新验证 Run 的幂等终态。"""

import unittest
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.exc import IntegrityError

from api.models import AgentRun
from api.run_storage import (
    mark_run_recovery_required, new_plan_draft_run, new_run, record_run_step,
    transition_run,
)
from src.agent.run_policy import RunLimits, RunStatus


class RunStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            # SQLite 离线测试只验证 SQL 转换；PostgreSQL 外键及竞争需另行验收。
            for name in ("users", "chat_sessions", "chat_messages"):
                await connection.exec_driver_sql(f"CREATE TABLE {name} (id CHAR(32) PRIMARY KEY)")
            await connection.run_sync(AgentRun.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_deadline_and_single_terminal_cas(self):
        now = datetime.now(UTC)
        run = new_run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                      RunLimits(max_steps=3, timeout_seconds=10), now)
        self.assertEqual(run.deadline_at, now + timedelta(seconds=10))
        async with self.sessions() as db:
            db.add(run)
            await db.commit()
            self.assertTrue(await transition_run(db, run.id, RunStatus.CREATED, RunStatus.RUNNING))
            await db.commit()
            self.assertFalse(await transition_run(db, run.id, RunStatus.CREATED, RunStatus.RUNNING))
            self.assertTrue(await transition_run(db, run.id, RunStatus.RUNNING, RunStatus.CANCELLED))
            await db.commit()
            self.assertFalse(await transition_run(db, run.id, RunStatus.RUNNING, RunStatus.SUCCEEDED))
            await db.refresh(run)
            self.assertEqual(run.status, RunStatus.CANCELLED)
            self.assertIsNotNone(run.finished_at)

    async def test_plan_draft_run_has_no_chat_or_plan_records(self):
        owner, request_id = uuid.uuid4(), uuid.uuid4()
        run = new_plan_draft_run(owner, request_id, RunLimits(max_steps=1))
        async with self.sessions() as db:
            db.add(run)
            await db.commit()
            await db.refresh(run)
            self.assertEqual(run.run_kind, "plan_draft")
            self.assertIsNone(run.session_id)
            self.assertIsNone(run.assistant_message_id)
            self.assertTrue(await transition_run(db, run.id, RunStatus.CREATED, RunStatus.RUNNING))
            self.assertTrue(await transition_run(db, run.id, RunStatus.RUNNING, RunStatus.SUCCEEDED))
            await db.commit()

        # 聊天 Run 的消息外键仍由数据库约束，不能借新类型绕开。
        invalid = new_plan_draft_run(owner, uuid.uuid4(), RunLimits(max_steps=1))
        invalid.run_kind = "chat"
        async with self.sessions() as db:
            db.add(invalid)
            with self.assertRaises(IntegrityError):
                await db.commit()
            await db.rollback()

    async def test_invalid_transition_rejected(self):
        async with self.sessions() as db:
            with self.assertRaises(ValueError):
                await transition_run(db, uuid.uuid4(), RunStatus.CREATED, RunStatus.SUCCEEDED)

    async def test_step_cas_never_double_counts(self):
        run = new_run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                      RunLimits(max_steps=2))
        async with self.sessions() as db:
            db.add(run)
            await db.commit()
            self.assertTrue(await transition_run(db, run.id, RunStatus.CREATED, RunStatus.RUNNING))
            self.assertTrue(await record_run_step(db, run.id, 1))
            self.assertFalse(await record_run_step(db, run.id, 1))
            self.assertTrue(await record_run_step(db, run.id, 2))
            self.assertFalse(await record_run_step(db, run.id, 3))
            await db.commit()
            await db.refresh(run)
            self.assertEqual(run.steps, 2)

    async def test_recovery_flag_fences_late_start_step_and_terminal(self):
        async with self.sessions() as db:
            created = new_run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                              RunLimits(max_steps=2))
            running = new_run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                              RunLimits(max_steps=2))
            db.add_all([created, running])
            await db.commit()
            self.assertTrue(await transition_run(db, running.id,
                                                RunStatus.CREATED, RunStatus.RUNNING))
            await db.commit()
            self.assertTrue(await mark_run_recovery_required(db, created.id))
            self.assertTrue(await mark_run_recovery_required(db, running.id))
            await db.commit()
            self.assertFalse(await transition_run(db, created.id,
                                                 RunStatus.CREATED, RunStatus.RUNNING))
            self.assertFalse(await record_run_step(db, running.id, 1))
            self.assertFalse(await transition_run(db, running.id,
                                                 RunStatus.RUNNING, RunStatus.SUCCEEDED))
            await db.refresh(created)
            await db.refresh(running)
            self.assertEqual((created.status, running.status, running.steps),
                             (RunStatus.CREATED, RunStatus.RUNNING, 0))


if __name__ == "__main__":
    unittest.main()
