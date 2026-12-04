"""T4 确认保存：真实 SQLite 事务、幂等重放与用户隔离。"""

import unittest
import uuid
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.auth import get_current_user
from api.db import get_db
from api.models import LearningPath, PlanDraftConfirmation, Task, Topic
from api.routers.plan_confirmations import router


class PlanConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = uuid.uuid4()
        self.other = uuid.uuid4()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            await conn.exec_driver_sql("CREATE TABLE users (id CHAR(32) PRIMARY KEY)")
            await conn.exec_driver_sql("INSERT INTO users (id) VALUES (?), (?)",
                                       (self.owner.hex, self.other.hex))
            for table in (LearningPath.__table__, Topic.__table__, Task.__table__,
                          PlanDraftConfirmation.__table__):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.owner)}

        async def session_override():
            async with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = session_override
        self.request_body = {
            "confirmation_id": str(uuid.uuid4()), "expected_weeks": 4,
            "draft": {
                "title": "FastAPI 学习计划", "summary": "四周内完成一个可运行的接口项目。",
                "topics": [{"title": "接口基础", "tasks": [
                    {"title": "创建接口", "deliverable": "可运行的 API",
                     "done_criteria": "请求返回 200"},
                    {"title": "编写测试", "deliverable": "接口测试文件",
                     "done_criteria": "测试全部通过"},
                ]}],
            },
        }

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def request(self, method, path, body=None):
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            return await client.request(method, path, json=body)

    async def counts(self):
        async with self.sessions() as db:
            counts = []
            for model in (LearningPath, Topic, Task, PlanDraftConfirmation):
                counts.append(await db.scalar(select(func.count()).select_from(model)))
            return tuple(counts)

    async def test_confirmation_persists_complete_plan_and_refresh_reads_it(self):
        self.assertEqual(await self.counts(), (0, 0, 0, 0))
        response = await self.request("POST", "/api/plan-drafts/confirm", self.request_body)
        self.assertEqual(response.status_code, 201)
        plan = response.json()["data"]["plan"]
        self.assertFalse(response.json()["data"]["replayed"])
        self.assertEqual(plan["expected_weeks"], 4)
        self.assertEqual([task["title"] for task in plan["topics"][0]["tasks"]],
                         ["创建接口", "编写测试"])
        self.assertEqual(plan["topics"][0]["tasks"][0]["deliverable"], "可运行的 API")
        self.assertEqual(await self.counts(), (1, 1, 2, 1))

        fetched = await self.request("GET", "/api/plan-drafts/confirmations/" +
                                     self.request_body["confirmation_id"])
        self.assertEqual(fetched.status_code, 200)
        self.assertEqual(fetched.json()["data"]["plan"], plan)
        listed = await self.request("GET", "/api/plan-drafts/saved")
        self.assertEqual(listed.json()["data"]["items"], [plan])

    async def test_replay_and_changed_payload_do_not_create_another_plan(self):
        first = await self.request("POST", "/api/plan-drafts/confirm", self.request_body)
        again = await self.request("POST", "/api/plan-drafts/confirm", self.request_body)
        changed = {**self.request_body, "expected_weeks": 5}
        conflict = await self.request("POST", "/api/plan-drafts/confirm", changed)
        self.assertEqual((first.status_code, again.status_code, conflict.status_code),
                         (201, 200, 409))
        self.assertTrue(again.json()["data"]["replayed"])
        self.assertEqual(again.json()["data"]["plan"]["id"],
                         first.json()["data"]["plan"]["id"])
        self.assertEqual(await self.counts(), (1, 1, 2, 1))

    async def test_invalid_draft_and_failed_task_write_leave_no_partial_plan(self):
        invalid = {**self.request_body, "draft": {**self.request_body["draft"],
                                                  "topics": []}}
        response = await self.request("POST", "/api/plan-drafts/confirm", invalid)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(await self.counts(), (0, 0, 0, 0))
        blank_task = {**self.request_body, "draft": {
            **self.request_body["draft"], "topics": [{"title": "接口基础", "tasks": [{
                "title": "创建接口", "deliverable": "   ", "done_criteria": "返回 200",
            }]}],
        }}
        self.assertEqual((await self.request("POST", "/api/plan-drafts/confirm",
                                             blank_task)).status_code, 422)
        self.assertEqual(await self.counts(), (0, 0, 0, 0))

        def fail_second_task(_mapper, _connection, target):
            if target.title == "编写测试":
                raise RuntimeError("simulated write failure")

        event.listen(Task, "before_insert", fail_second_task)
        try:
            failed = await self.request("POST", "/api/plan-drafts/confirm", self.request_body)
        finally:
            event.remove(Task, "before_insert", fail_second_task)
        self.assertEqual(failed.status_code, 503)
        self.assertEqual(await self.counts(), (0, 0, 0, 0))

    async def test_other_user_cannot_read_confirmation_or_saved_list(self):
        saved = await self.request("POST", "/api/plan-drafts/confirm", self.request_body)
        self.assertEqual(saved.status_code, 201)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.other)}
        by_id = await self.request("GET", "/api/plan-drafts/confirmations/" +
                                   self.request_body["confirmation_id"])
        listed = await self.request("GET", "/api/plan-drafts/saved")
        self.assertEqual(by_id.status_code, 404)
        self.assertEqual(listed.json()["data"]["items"], [])


if __name__ == "__main__":
    unittest.main()
