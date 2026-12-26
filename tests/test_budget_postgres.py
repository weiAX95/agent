"""一次性 PostgreSQL 预算迁移与跨会话并发预留验证。"""

import asyncio
import os
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from redis.asyncio import Redis
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.budget_storage import reserve_run_budget, settle_run_budget_from_usage
from api.budget_accounts import provision_budget_account
from api.models import (
    AgentRun, ChatMessage, ChatSession, GatewayBudgetAccount,
    GatewayBudgetAdjustment, GatewayBudgetReservation, GatewayModelCall,
    GatewayPriceVersion, GatewayUsageEvent, User,
)
from api.redis_admission import AdmissionDenied, _keys
from api.run_storage import new_plan_draft_run, new_run, transition_run
from api.usage_storage import record_usage_receipt, start_model_call
from api.usage_attempt_sink import DatabaseAttemptSink
from api.run_admission import GatewayAdmissionPolicy, RunAdmission
from src.agent.budget_policy import BudgetExceeded
from src.agent.physical_transport import MeteredRun
from src.agent.run_policy import RunLimits, RunStatus
from src.agent.usage_pricing import TokenUsage


DB_URL = os.getenv("BUDGET_TEST_POSTGRES_URL")


@unittest.skipUnless(
    DB_URL and os.getenv("BUDGET_TEST_POSTGRES_ALLOW_REBUILD") == "1",
    "仅在一次性 gateway_m4_test 数据库运行",
)
class BudgetPostgresTests(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def database(self):
        if make_url(DB_URL).database != "gateway_m4_test":
            raise ValueError("预算并发测试仅允许 gateway_m4_test 数据库")
        engine = create_async_engine(DB_URL)
        try:
            async with engine.begin() as connection:
                self.assertEqual(await connection.scalar(text("SELECT current_database()")), "gateway_m4_test")
                for table in (User.__table__, ChatSession.__table__, ChatMessage.__table__,
                              AgentRun.__table__, GatewayPriceVersion.__table__,
                              GatewayModelCall.__table__, GatewayUsageEvent.__table__):
                    await connection.run_sync(table.create, checkfirst=True)
                driver = (await connection.get_raw_connection()).driver_connection
                for name in ("20261124_gateway_budget_reservations.sql",
                             "20261224_gateway_run_admissions.sql"):
                    migration = (Path("migrations") / name).read_text()
                    for _ in range(2):
                        await driver.execute(migration)
                for name in ("gateway_budget_accounts", "gateway_budget_reservations",
                             "gateway_budget_adjustments", "gateway_run_admissions"):
                    self.assertIsNotNone(await connection.scalar(text(
                        "SELECT to_regclass(:name)"), {"name": f"public.{name}"}))

            yield async_sessionmaker(engine, expire_on_commit=False)
        finally:
            await engine.dispose()

    async def test_migration_and_parallel_reservation(self):
        async with self.database() as sessions:
            owner, session_id = uuid.uuid4(), uuid.uuid4()
            today = datetime.now(UTC).date()
            async with sessions() as db:
                db.add(User(id=owner, username=f"m4-{owner}", hashed_password="test"))
                await db.flush()
                db.add(ChatSession(id=session_id, owner_id=owner,
                                   title="M4 并发", checkpoint_thread_id=str(session_id)))
                await db.flush()
                run_ids = []
                for seq in (1, 2):
                    request_id, message_id = uuid.uuid4(), uuid.uuid4()
                    db.add(ChatMessage(id=message_id, session_id=session_id,
                                       request_id=request_id, seq=seq, role="assistant",
                                       status="streaming", content=""))
                    await db.flush()
                    run = new_run(owner, session_id, request_id, message_id, RunLimits())
                    db.add(run)
                    run_ids.append(run.id)
                account = GatewayBudgetAccount(
                    id=uuid.uuid4(), owner_id=owner, currency="USD",
                    budget_date=today, limit_amount=Decimal("10"),
                )
                db.add(account)
                await db.commit()

            async def claim(run_id):
                async with sessions() as db:
                    try:
                        reservation = await reserve_run_budget(
                            db, run_id, owner, "USD", today, Decimal("7"),
                        )
                        await db.commit()
                        return reservation.id
                    except BudgetExceeded as exc:
                        await db.rollback()
                        return exc.code

            outcomes = await asyncio.gather(*(claim(run_id) for run_id in run_ids))
            self.assertEqual(sum(isinstance(item, uuid.UUID) for item in outcomes), 1)
            self.assertIn(BudgetExceeded.code, outcomes)
            winner = run_ids[0] if isinstance(outcomes[0], uuid.UUID) else run_ids[1]
            repeated = await asyncio.gather(claim(winner), claim(winner))
            self.assertEqual(repeated, [next(item for item in outcomes
                                              if isinstance(item, uuid.UUID))] * 2)
            async with sessions() as db:
                stored = await db.get(GatewayBudgetAccount, account.id)
                self.assertEqual(stored.reserved_amount, Decimal("7"))
                rows = (await db.scalars(select(GatewayBudgetReservation).where(
                    GatewayBudgetReservation.account_id == account.id,
                ))).all()
                self.assertEqual(len(rows), 1)

            async with sessions() as db:
                db.add(GatewayPriceVersion(
                    id=f"m4-{winner}", provider="test", model="m4", currency="USD",
                    input_per_million=Decimal("1"), output_per_million=Decimal("0"),
                    cached_input_per_million=Decimal("0"),
                    effective_at=datetime.now(UTC),
                ))
                await db.flush()
                call = await start_model_call(db, winner, owner, "test", "m4")
                await transition_run(db, winner, RunStatus.CREATED, RunStatus.RUNNING)
                await record_usage_receipt(db, call.id, "actual", "succeeded",
                                           TokenUsage(2_000_000, 0, 0), "provider")
                await transition_run(db, winner, RunStatus.RUNNING, RunStatus.SUCCEEDED)
                await db.commit()

            sync_engine = create_engine(make_url(DB_URL).set(drivername="postgresql+psycopg"))
            try:
                sink = DatabaseAttemptSink(sync_engine, sessions)
                with self.assertRaisesRegex(ValueError, "不可再发起"):
                    sink.start(MeteredRun(winner, owner), "test", "m4")
            finally:
                sync_engine.dispose()

            async def settle():
                async with sessions() as db:
                    result = await settle_run_budget_from_usage(db, winner, owner)
                    await db.commit()
                    return result.confirmed_cost

            self.assertEqual(await asyncio.gather(settle(), settle()),
                             [Decimal("2"), Decimal("2")])
            async with sessions() as db:
                stored = await db.get(GatewayBudgetAccount, account.id)
                self.assertEqual((stored.spent_amount, stored.reserved_amount),
                                 (Decimal("2"), Decimal("0")))
                adjustments = (await db.scalars(select(GatewayBudgetAdjustment).where(
                    GatewayBudgetAdjustment.reservation_id == rows[0].id,
                ))).all()
                self.assertEqual(len(adjustments), 1)

            redis_url = os.getenv("ADMISSION_TEST_REDIS_URL")
            if redis_url:
                redis = Redis.from_url(redis_url, decode_responses=True)
                try:
                    await redis.ping()
                    other_run = run_ids[1] if winner == run_ids[0] else run_ids[0]
                    admission = RunAdmission(
                        redis, GatewayAdmissionPolicy(5, 1, "USD", Decimal("3")),
                    )
                    async with sessions() as db:
                        await transition_run(db, other_run, RunStatus.CREATED, RunStatus.RUNNING)
                        await db.commit()
                        await admission.admit(db, other_run, owner, 60)
                        stored = await db.get(GatewayBudgetAccount, account.id)
                        self.assertEqual(stored.reserved_amount, Decimal("3"))
                        await transition_run(db, other_run, RunStatus.RUNNING, RunStatus.SUCCEEDED)
                        await db.commit()
                        await admission.after_execution(db, other_run, owner)
                        await db.refresh(stored)
                        self.assertEqual((stored.spent_amount, stored.reserved_amount),
                                         (Decimal("2"), Decimal("0")))
                finally:
                    await redis.aclose()

            # 两个 Worker 同时为新用户建当日账户，只能得到同一行。
            new_owner = uuid.uuid4()
            async with sessions() as db:
                db.add(User(id=new_owner, username=f"m4-provision-{new_owner}",
                            hashed_password="test"))
                await db.commit()

            async def provision():
                async with sessions() as db:
                    account = await provision_budget_account(
                        db, new_owner, "USD", today, Decimal("10"),
                    )
                    await db.commit()
                    return account.id

            provisioned = await asyncio.gather(provision(), provision())
            self.assertEqual(provisioned[0], provisioned[1])

    @unittest.skipUnless(os.getenv("ADMISSION_TEST_REDIS_URL") and os.getenv("REDIS_TEST_URL"),
                         "需要两个隔离的 Redis 逻辑库")
    async def test_split_redis_shares_concurrency_rpm_and_budget(self):
        clients = [Redis.from_url(os.environ[name], decode_responses=True)
                   for name in ("ADMISSION_TEST_REDIS_URL", "REDIS_TEST_URL")]
        for client in clients:
            self.addAsyncCleanup(client.aclose)
        policy = GatewayAdmissionPolicy(3, 1, "USD", Decimal("3"))
        gates = [RunAdmission(client, policy) for client in clients]
        owner, sid, mid, request = (uuid.uuid4() for _ in range(4))
        rpm, leases = _keys(owner)
        async with self.database() as sessions:
            async with sessions() as db:
                db.add(User(id=owner, username=f"split-{owner}", hashed_password="test"))
                await db.flush()
                account = await provision_budget_account(
                    db, owner, "USD", datetime.now(UTC).date(), Decimal("10"))
                db.add(ChatSession(id=sid, owner_id=owner, title="分库", checkpoint_thread_id=str(sid)))
                await db.flush()
                db.add(ChatMessage(id=mid, session_id=sid, request_id=request, seq=1,
                                   role="assistant", status="streaming", content=""))
                await db.flush()
                runs = [new_run(owner, sid, request, mid, RunLimits())]
                runs.extend(new_plan_draft_run(owner, uuid.uuid4(), RunLimits()) for _ in range(4))
                db.add_all(runs)
                await db.flush()
                for run in runs:
                    self.assertTrue(await transition_run(db, run.id, RunStatus.CREATED, RunStatus.RUNNING))
                await db.commit()

            # 两个会话各自取得数据库连接后再同步申请，避免连接初始化把竞争变成先后请求。
            ready = asyncio.Barrier(2)

            async def race(i):
                async with sessions() as db:
                    await db.connection()
                    await asyncio.wait_for(ready.wait(), timeout=10)
                    try:
                        await gates[i].admit(db, runs[i].id, owner, 60)
                    except AdmissionDenied as exc:
                        return exc.code

            async def finish(gate, run):
                async with sessions() as db:
                    self.assertTrue(await transition_run(db, run.id, RunStatus.RUNNING, RunStatus.CANCELLED))
                    await db.commit()
                    await gate.after_execution(db, run.id, owner)

            # 两个 Redis 逻辑库中的聊天与草稿共用同一用户的并发名额。
            outcomes = await asyncio.gather(race(0), race(1))
            self.assertCountEqual(outcomes, [None, "GATEWAY_CONCURRENCY_EXCEEDED"])
            winner = outcomes.index(None)
            other = 1 - winner
            self.assertEqual(await clients[winner].zrange(leases, 0, -1), [str(runs[winner].id)])
            self.assertEqual(await clients[other].zcard(leases), 0)
            async with sessions() as db:
                self.assertEqual((await db.get(GatewayBudgetAccount, account.id)).reserved_amount, 3)
                self.assertEqual((await db.scalars(select(GatewayBudgetReservation.run_id).where(
                    GatewayBudgetReservation.account_id == account.id))).all(), [runs[winner].id])

            await finish(gates[winner], runs[winner])
            async with sessions() as db:
                await gates[other].admit(db, runs[2].id, owner, 60)
            await finish(gates[other], runs[2])

            # 第三次因预算不足释放租约，但仍消耗 RPM，切回另一个库也不能再次申请。
            costly = RunAdmission(clients[winner], GatewayAdmissionPolicy(3, 1, "USD", Decimal("11")))
            async with sessions() as db:
                with self.assertRaises(BudgetExceeded):
                    await costly.admit(db, runs[3].id, owner, 60)
            self.assertLess(await clients[other].zcard(rpm), policy.rpm_limit)
            async with sessions() as db:
                with self.assertRaises(AdmissionDenied) as rejected:
                    await gates[other].admit(db, runs[4].id, owner, 60)
                self.assertEqual(rejected.exception.code, "GATEWAY_RPM_EXCEEDED")
                stored = await db.get(GatewayBudgetAccount, account.id)
                self.assertEqual((stored.reserved_amount, stored.spent_amount), (0, 0))
            for client in clients:
                self.assertEqual(await client.zcard(leases), 0)
