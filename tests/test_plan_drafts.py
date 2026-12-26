"""Plan draft HTTP contract with a real Run transaction and fake model."""

import unittest
import uuid
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.auth import get_current_user
from api.db import get_db
from api.models import AgentRun
from api.plan_drafts import PlanDraft, PlanTask, PlanTopic
from api.redis_admission import AdmissionDenied
from api.routers.plan_drafts import router
from src.agent.physical_transport import active_metered_run


class PlanDraftApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for name in ("users", "chat_sessions", "chat_messages"):
                await connection.exec_driver_sql(f"CREATE TABLE {name} (id CHAR(32) PRIMARY KEY)")
            await connection.run_sync(AgentRun.__table__.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.owner = uuid.uuid4()
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.owner)}
        async def session_override():
            async with self.sessions() as db:
                yield db
        self.app.dependency_overrides[get_db] = session_override
        self.valid_request = {"goal": "学会 FastAPI", "weeks": 4, "hours_per_week": 6}

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def runs(self):
        async with self.sessions() as db:
            return (await db.scalars(select(AgentRun))).all()

    async def request(self, payload):
        async with AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            return await client.post("/api/plan-drafts", json=payload)

    async def test_missing_constraints_ask_questions_without_calling_model(self):
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            response = await self.request({"goal": "学会 FastAPI"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "needs_clarification")
        self.assertEqual(len(response.json()["questions"]), 2)
        self.assertIsNone(response.json()["draft"])
        self.assertNotIn("X-Run-ID", response.headers)
        generate.assert_not_called()
        self.assertEqual(await self.runs(), [])

    async def test_complete_constraints_return_valid_unsaved_draft(self):
        draft = PlanDraft(
            title="FastAPI 学习计划",
            summary="四周完成接口开发与验证。",
            topics=[PlanTopic(
                title="接口基础",
                tasks=[PlanTask(
                    title="实现接口",
                    deliverable="可运行的 API",
                    done_criteria="启动后返回 200",
                )],
            )],
        )
        observed = []
        def generate(_request):
            observed.append(active_metered_run.get())
            return draft
        with patch("api.routers.plan_drafts.generate_plan_draft", side_effect=generate) as model:
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "draft")
        self.assertEqual(response.json()["draft"]["topics"][0]["tasks"][0]["title"], "实现接口")
        model.assert_called_once()
        self.assertEqual(len(observed), 1)
        runs = await self.runs()
        self.assertEqual(len(runs), 1)
        self.assertEqual(observed[0].run_id, runs[0].id)
        self.assertEqual(response.headers["X-Run-ID"], str(runs[0].id))
        self.assertEqual(observed[0].owner_id, self.owner)
        self.assertEqual((runs[0].run_kind, runs[0].status), ("plan_draft", "succeeded"))
        self.assertIsNone(runs[0].session_id)

    async def test_invalid_constraints_and_missing_auth_do_not_call_model(self):
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            invalid = await self.request({**self.valid_request, "weeks": 0})
            self.app.dependency_overrides.pop(get_current_user)
            unauthorized = await self.request(self.valid_request)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(unauthorized.status_code, 401)
        self.assertNotIn("X-Run-ID", invalid.headers)
        self.assertNotIn("X-Run-ID", unauthorized.headers)
        generate.assert_not_called()
        self.assertEqual(await self.runs(), [])

    async def test_model_failure_has_stable_error_response(self):
        with patch("api.routers.plan_drafts.generate_plan_draft", side_effect=RuntimeError("model down")):
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "计划草稿生成失败，请稍后重试")
        run = (await self.runs())[0]
        self.assertEqual(run.status, "failed")
        self.assertEqual(response.headers["X-Run-ID"], str(run.id))

    async def test_finalization_failure_keeps_original_run_identity(self):
        class Admission:
            async def admit(self, *_args):
                pass

            async def after_execution(self, *_args):
                raise RuntimeError("settlement unavailable")

        self.app.state.gateway_admission = Admission()
        draft = PlanDraft(
            title="FastAPI 学习计划", summary="四周完成接口开发与验证。",
            topics=[PlanTopic(title="接口基础", tasks=[PlanTask(
                title="实现接口", deliverable="可运行 API", done_criteria="请求返回 200",
            )])],
        )
        with patch("api.routers.plan_drafts.generate_plan_draft", return_value=draft), \
             self.assertLogs("api.plan_draft_run", level="ERROR"):
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["X-Run-ID"], str((await self.runs())[0].id))

    async def test_gateway_admission_precedes_model_and_settles_terminal_run(self):
        events = []

        class Admission:
            async def admit(self, _db, run_id, owner_id, _timeout):
                events.append(("admit", run_id, owner_id))

            async def after_execution(self, _db, run_id, owner_id):
                run = (await self.runs())[0]
                events.append(("settle", run_id, owner_id, run.status))

            async def runs(self):
                return await testcase.runs()

        testcase = self
        self.app.state.gateway_admission = Admission()
        draft = PlanDraft(
            title="FastAPI 学习计划", summary="按周学习并交付接口。",
            topics=[PlanTopic(title="接口基础", tasks=[PlanTask(
                title="实现接口", deliverable="可运行的 API", done_criteria="请求返回 200",
            )])],
        )

        def generate(_request):
            events.append(("model", active_metered_run.get().run_id))
            return draft

        with patch("api.routers.plan_drafts.generate_plan_draft", side_effect=generate):
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([event[0] for event in events], ["admit", "model", "settle"])
        self.assertEqual(events[0][1], events[1][1])
        self.assertEqual(events[1][1], events[2][1])
        self.assertEqual(events[2][3], "succeeded")

    async def test_gateway_rejection_never_calls_model(self):
        class Admission:
            async def admit(self, _db, _run_id, _owner_id, _timeout):
                raise AdmissionDenied("GATEWAY_RPM_EXCEEDED")

        self.app.state.gateway_admission = Admission()
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"]["code"], "GATEWAY_RPM_EXCEEDED")
        self.assertEqual(response.headers["X-Run-ID"], str((await self.runs())[0].id))
        generate.assert_not_called()
        self.assertEqual((await self.runs())[0].status, "failed")

    async def test_admission_rollback_preserves_rejection_and_failed_run(self):
        class Admission:
            async def admit(self, db, run_id, _owner_id, _timeout):
                # 准入检查先读库再拒绝。回滚活动事务会使已加载的 Run 属性过期。
                await db.scalar(select(AgentRun.id).where(AgentRun.id == run_id))
                await db.rollback()
                raise AdmissionDenied("GATEWAY_CONCURRENCY_EXCEEDED")

        self.app.state.gateway_admission = Admission()
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            response = await self.request(self.valid_request)
        generate.assert_not_called()
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["detail"]["code"], "GATEWAY_CONCURRENCY_EXCEEDED")
        run, = await self.runs()
        self.assertEqual(response.headers["X-Run-ID"], str(run.id))
        self.assertEqual(run.status, "failed")


if __name__ == "__main__":
    unittest.main()
