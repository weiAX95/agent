"""M6 审批边界，用真实 JWT 依赖和独立 HTTP 请求校验所有权、时限及原子写入。"""

import asyncio
import os
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import jwt
from fastapi import FastAPI, HTTPException
from sqlalchemy import inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.config import settings
from api.db import get_db
from api.models import (
    AgentRun, ChatMessage, ChatSession, LearningPath, Task, TaskProgressEntry,
    ToolApproval, ToolAuditEvent, Topic, User,
)
from api.run_storage import new_run
from api.tool_approvals import propose_progress, router
from src.agent.run_policy import RunLimits, RunStatus


BASE = "/api/tool-approvals"
PG_URL = os.getenv("TOOL_APPROVAL_TEST_POSTGRES_URL")
SUMMARY = "完成第 1 次实验，输出 3 组记录。"


class ApprovalFixture(unittest.IsolatedAsyncioTestCase):
    url = "sqlite+aiosqlite:///:memory:"

    async def asyncSetUp(self):
        self.engine = create_async_engine(self.url)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            sqlite = conn.dialect.name == "sqlite"
            if sqlite:
                await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            else:
                self.assertEqual(await conn.scalar(text("SELECT current_database()")), "gateway_tool_test")
                self.assertEqual(await conn.run_sync(lambda c: inspect(c).get_table_names(schema="public")), [])
            for model in (User, ChatSession, ChatMessage, AgentRun, LearningPath, Topic, Task, TaskProgressEntry):
                await conn.run_sync(model.__table__.create)
            if sqlite:
                await conn.run_sync(ToolApproval.__table__.create)
            else:
                # 一次性 PostgreSQL 按正式迁移建审批表，同时验证重复执行迁移。
                raw = (await conn.get_raw_connection()).driver_connection
                sql = Path("migrations/20261226_gateway_tool_safety.sql").read_text()
                await raw.execute(sql)
                await raw.execute(sql)

        self.owner, self.other, self.session, self.path, self.task = (uuid.uuid4() for _ in range(5))
        async with self.sessions() as db:
            db.add_all([User(id=user, username=f"u-{user}", hashed_password="unused")
                        for user in (self.owner, self.other)])
            await db.flush()
            db.add(ChatSession(id=self.session, owner_id=self.owner, checkpoint_thread_id=str(self.session)))
            db.add(LearningPath(id=self.path, owner_id=str(self.owner), title="计划", topics=[
                Topic(title="主题", tasks=[Task(id=self.task, title="验证实验")]),
            ]))
            await db.flush()
            request, message = uuid.uuid4(), uuid.uuid4()
            db.add(ChatMessage(id=message, session_id=self.session, seq=1, request_id=request,
                               role="assistant", status="streaming", content="私密聊天原文"))
            await db.flush()
            run = new_run(self.owner, self.session, request, message, RunLimits())
            self.run = run.id
            run.status = RunStatus.RUNNING
            db.add(run)
            await db.commit()

        app = FastAPI()
        app.include_router(router)
        self.barrier = None
        self.pids = set()

        async def test_db():
            async with self.sessions() as db:
                if self.barrier:
                    self.pids.add(await db.scalar(text("SELECT pg_backend_pid()")))
                    await asyncio.wait_for(self.barrier.wait(), timeout=5)
                yield db

        app.dependency_overrides[get_db] = test_db
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        self.addAsyncCleanup(self.client.aclose)
        self.key = os.urandom(32).hex()
        self.enterContext(patch.object(settings, "jwt_verifying_key", self.key))

    def auth(self, owner=None):
        token = jwt.encode({
            "sub": str(owner or self.owner), "iss": settings.jwt_issuer, "aud": settings.jwt_audience,
            "exp": datetime.now(UTC) + timedelta(minutes=2),
        }, self.key, algorithm="HS256")
        return {"Authorization": f"Bearer {token}"}

    async def change(self, model=AgentRun, key=None, **values):
        async with self.sessions.begin() as db:
            await db.execute(update(model).where(model.id == (key or self.run)).values(**values))

    async def propose(self, **overrides):
        args = dict(owner_id=self.owner, run_id=self.run, task_id=str(self.task), kind="progress", summary=SUMMARY)
        async with self.sessions() as db:
            result = await propose_progress(db, **(args | overrides))
        self.assertEqual(result["status"], "waiting_approval")
        self.approval = uuid.UUID(result["approval_id"])
        self.endpoint = f"{BASE}/{self.approval}/decision"
        return self.approval

    async def fail_propose(self, status, **overrides):
        with self.assertRaises(HTTPException) as error:
            await self.propose(**overrides)
        self.assertEqual(error.exception.status_code, status)

    async def pending(self):
        response = await self.client.get(BASE, params={"session_id": self.session}, headers=self.auth())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertNotIn("私密聊天原文", response.text)
        return response.json()["data"]["items"]

    async def decide(self, decision="approve", owner=None, **extra):
        return await self.client.post(self.endpoint, headers=self.auth(owner), json={"decision": decision, **extra})

    async def rows(self, model):
        async with self.sessions() as db:
            return list(await db.scalars(select(model)))


class ToolApprovalTests(ApprovalFixture):
    async def test_proposal_then_explicit_approval_and_response_lost_replay(self):
        first = await self.propose(summary=" " + SUMMARY)
        first_row, = await self.rows(ToolApproval)
        self.assertEqual(first_row.expires_at - first_row.created_at, timedelta(minutes=10))
        self.assertEqual(await self.propose(), first)
        await self.fail_propose(409, summary="替换摘要")
        await self.fail_propose(409, kind="result")
        row, = await self.rows(ToolApproval)
        self.assertEqual(row.expires_at, first_row.expires_at)
        self.assertEqual(await self.pending(), [])
        self.assertEqual((await self.decide()).status_code, 409)
        self.assertEqual(await self.rows(TaskProgressEntry), [])

        await self.change(status="succeeded")
        item, = await self.pending()
        self.assertEqual((item["id"], item["task_title"], item["kind"], item["summary"]),
                         (str(first), "验证实验", "progress", SUMMARY))
        for replayed in (False, True):
            response = await self.decide()
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json()["data"], {
                "id": str(first), "task_id": str(self.task), "status": "approved", "replayed": replayed,
            })
        self.assertEqual((await self.decide("reject")).status_code, 409)
        self.assertEqual(await self.pending(), [])
        progress, = await self.rows(TaskProgressEntry)
        self.assertEqual((progress.id, progress.task_id, progress.kind, progress.owner_id, progress.summary),
                         (first, self.task, "progress", str(self.owner), SUMMARY))

    async def test_permission_revocation_before_decision_can_only_reject(self):
        await self.propose()
        await self.change(status="succeeded")
        with patch.dict(os.environ, {"GATEWAY_TOOL_PERMISSIONS_JSON": "{}"}):
            self.assertEqual((await self.decide()).status_code, 403)
            self.assertEqual((await self.decide("reject")).status_code, 200)
        self.assertEqual(await self.rows(TaskProgressEntry), [])

    async def test_reject_is_terminal(self):
        await self.propose(kind="result")
        await self.change(status="succeeded")
        for replayed in (False, True):
            response = await self.decide("reject")
            self.assertEqual(response.json()["data"]["status"], "rejected")
            self.assertEqual(response.json()["data"]["replayed"], replayed)
        self.assertEqual((await self.decide()).status_code, 409)
        self.assertEqual(await self.rows(TaskProgressEntry), [])
        self.assertEqual(await self.pending(), [])

    async def test_jwt_and_cross_account_or_cross_session_controls(self):
        await self.fail_propose(404, owner_id=self.other)
        await self.change(LearningPath, self.path, owner_id=str(self.other))
        await self.fail_propose(404)
        await self.change(LearningPath, self.path, owner_id=str(self.owner))
        await self.propose()
        await self.change(status="succeeded")
        params = {"session_id": self.session}
        self.assertEqual((await self.client.get(BASE, params=params)).status_code, 401)
        self.assertEqual((await self.client.post(self.endpoint, json={"decision": "approve"})).status_code, 401)
        other = await self.client.get(BASE, params=params, headers=self.auth(self.other))
        self.assertEqual(other.status_code, 404)
        self.assertNotIn(SUMMARY, other.text)
        for action in ("approve", "reject"):
            self.assertEqual((await self.decide(action, self.other)).status_code, 404)
        other_session = uuid.uuid4()
        async with self.sessions.begin() as db:
            db.add(ChatSession(id=other_session, owner_id=self.owner, checkpoint_thread_id=str(other_session)))
        other = await self.client.get(BASE, params={"session_id": other_session}, headers=self.auth())
        self.assertEqual(other.json()["data"]["items"], [])
        self.assertEqual(await self.rows(TaskProgressEntry), [])

    async def test_invalid_arguments_and_decision_cannot_substitute_payload(self):
        for overrides in ({"kind": "delete"}, {"task_id": "abc"}, {"summary": " "},
                          {"summary": "x" * 2001}, {"summary": "\x00"}, {"summary": "\ud800"}):
            await self.fail_propose(422, **overrides)
        self.assertEqual(await self.rows(ToolApproval), [])
        await self.propose()
        await self.change(status="succeeded")
        for key in ("user_id", "task_id", "kind", "summary", "run_id", "expires_at"):
            self.assertEqual((await self.decide(**{key: "replacement"})).status_code, 422)
        self.assertEqual((await self.decide("yes")).status_code, 422)
        self.assertEqual((await self.pending())[0]["summary"], SUMMARY)
        self.assertEqual(await self.rows(TaskProgressEntry), [])

    async def test_failed_cancelled_timed_out_or_unresolved_run_cannot_write(self):
        await self.propose()
        for status, recovery in (("failed", False), ("cancelled", False),
                                 ("timed_out", False), ("running", True), ("succeeded", True)):
            await self.change(status=status, recovery_required=recovery)
            await self.fail_propose(409)
            self.assertEqual(await self.pending(), [])
            self.assertEqual((await self.decide()).status_code, 409)
        await self.change(status="running", recovery_required=False, deadline_at=datetime.now(UTC))
        await self.fail_propose(409)
        self.assertEqual(await self.rows(TaskProgressEntry), [])

    async def test_recheck_revoked_access_at_decision_time(self):
        await self.propose()
        await self.change(status="succeeded")
        now = datetime.now(UTC)
        for model, key, field, blocked, previous in (
            (User, self.owner, "is_active", False, True),
            (LearningPath, self.path, "owner_id", str(self.other), str(self.owner)),
            (LearningPath, self.path, "deleted_at", now, None),
            (LearningPath, self.path, "status", "archived", "active"),
            (ChatSession, self.session, "deleted_at", now, None),
        ):
            await self.change(model, key, **{field: blocked})
            if model is ChatSession:
                res = await self.client.get(BASE, params={"session_id": self.session}, headers=self.auth())
                self.assertEqual(res.status_code, 404)
            else:
                self.assertEqual(await self.pending(), [])
            self.assertEqual((await self.decide()).status_code, 404)
            self.assertEqual(await self.rows(TaskProgressEntry), [])
            await self.change(model, key, **{field: previous})

    async def test_expiry_at_exact_boundary_persists_without_writing(self):
        await self.propose()
        await self.change(status="succeeded")
        approval, = await self.rows(ToolApproval)
        with patch("api.tool_approvals._now", return_value=approval.expires_at.replace(tzinfo=UTC)):
            self.assertEqual(await self.pending(), [])
            self.assertEqual((await self.decide()).status_code, 410)
        self.assertEqual((await self.decide("reject")).status_code, 410)
        self.assertEqual((await self.rows(ToolApproval))[0].status, "expired")
        self.assertEqual(await self.rows(TaskProgressEntry), [])

    async def test_record_conflict_rolls_back_approval(self):
        await self.propose()
        await self.change(status="succeeded")
        async with self.sessions.begin() as db:
            db.add(TaskProgressEntry(id=self.approval, task_id=self.task, owner_id=str(self.owner),
                                     summary="已有记录", kind="result"))
        self.assertEqual((await self.decide()).status_code, 409)
        self.assertEqual((await self.pending())[0]["id"], str(self.approval))
        row, = await self.rows(TaskProgressEntry)
        self.assertEqual(row.summary, "已有记录")


@unittest.skipUnless(PG_URL, "仅在一次性空库 gateway_tool_test 上并发验证")
class ToolApprovalPostgresTests(ApprovalFixture):
    url = PG_URL

    async def asyncSetUp(self):
        target = make_url(self.url)
        self.assertEqual(target.drivername, "postgresql+asyncpg")
        self.assertEqual(target.database, "gateway_tool_test")
        await super().asyncSetUp()

    async def test_two_workers_commit_one_approval_and_record(self):
        await self.propose()
        await self.change(status="succeeded")
        self.barrier = asyncio.Barrier(2)
        responses = await asyncio.wait_for(asyncio.gather(self.decide(), self.decide()), timeout=12)
        self.assertEqual(len(self.pids), 2)
        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(sorted(response.json()["data"]["replayed"] for response in responses), [False, True])
        record, = await self.rows(TaskProgressEntry)
        self.assertEqual(record.id, self.approval)
        self.assertEqual((await self.rows(ToolApproval))[0].status, "approved")

        # 在同一份刚迁移的库里检查落库后的防篡改约束。
        async with self.sessions.begin() as db:
            db.add(ToolAuditEvent(owner_id=self.owner, run_id=self.run, call_id=uuid.uuid4(),
                                  scope="chat", tool_name="propose_task_progress", phase="end",
                                  outcome="waiting_approval", output_bytes=0, elapsed_ms=1))
        for statement, error in (
            ("UPDATE tool_approvals SET summary='changed'", "invalid tool approval transition"),
            ("UPDATE tool_approvals SET status='rejected'", "invalid tool approval transition"),
            ("UPDATE tool_audit_events SET outcome='failed'", "tool audit events are append-only"),
            ("DELETE FROM tool_audit_events", "tool audit events are append-only"),
        ):
            with self.assertRaisesRegex(DBAPIError, error):
                async with self.sessions.begin() as db:
                    await db.execute(text(statement))
