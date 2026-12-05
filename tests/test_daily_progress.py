"""T5 每日推进：保存的状态是推荐与跨会话读取的唯一依据。"""

import unittest
import uuid
import json
import warnings
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.auth import get_current_user
from api.db import get_db
from api.models import LearningPath, Task, Topic
from api.routers.plan_confirmations import router as plans_router
from api.routers.tasks import router as tasks_router
from src.agent.task_tool import ChatAgentContext, read_today_tasks


class DailyProgressTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.path_id = uuid.uuid4()
        self.first_id = uuid.uuid4()
        self.second_id = uuid.uuid4()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            for table in (LearningPath.__table__, Topic.__table__, Task.__table__):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            path = LearningPath(id=self.path_id, owner_id=self.owner, title="学习 FastAPI")
            topic = Topic(id=uuid.uuid4(), title="接口基础", order_index=0)
            topic.tasks.extend([
                Task(id=self.first_id, title="实现接口", status="todo", order_index=0,
                     deliverable="接口文件", done_criteria="返回 200"),
                Task(id=self.second_id, title="编写测试", status="todo", order_index=1),
            ])
            path.topics.append(topic)
            db.add(path)
            await db.commit()
        self.app = FastAPI()
        self.app.include_router(tasks_router)
        self.app.include_router(plans_router)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.owner}

        async def session_override():
            async with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = session_override

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def request(self, method, path, body=None):
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
            return await client.request(method, path, json=body)

    async def today(self):
        return await self.request("GET", f"/api/paths/{self.path_id}/today")

    async def change(self, task_id, status, expected):
        return await self.request("PATCH", f"/api/tasks/{task_id}/status",
                                  {"status": status, "expected_status": expected})

    async def test_recommendation_tracks_persisted_transitions(self):
        first = (await self.today()).json()["data"]
        self.assertEqual(first["suggestion"]["task_id"], str(self.first_id))
        self.assertEqual(first["counts"], {"todo": 2, "in_progress": 0, "done": 0})
        self.assertIn("按计划顺序", first["reason"])

        self.assertEqual((await self.change(self.second_id, "in_progress", "todo")).status_code, 200)
        active = (await self.today()).json()["data"]
        self.assertEqual(active["suggestion"]["task_id"], str(self.second_id))
        self.assertIn("已标记为进行中", active["reason"])
        self.assertEqual((await self.change(self.second_id, "done", "in_progress")).status_code, 200)
        self.assertEqual((await self.today()).json()["data"]["suggestion"]["task_id"], str(self.first_id))
        self.assertEqual((await self.change(self.first_id, "in_progress", "todo")).status_code, 200)
        self.assertEqual((await self.change(self.first_id, "done", "in_progress")).status_code, 200)
        complete = (await self.today()).json()["data"]
        self.assertIsNone(complete["suggestion"])
        self.assertEqual(complete["counts"]["done"], 2)
        self.assertIn("请核对", complete["reason"])

    async def test_stale_and_invalid_updates_do_not_change_status(self):
        self.assertEqual((await self.change(self.first_id, "done", "todo")).status_code, 400)
        self.assertEqual((await self.change(self.first_id, "in_progress", "done")).status_code, 409)
        self.assertEqual((await self.change(self.first_id, "in_progress", "todo")).status_code, 200)
        self.assertEqual((await self.change(self.first_id, "in_progress", "todo")).status_code, 409)
        self.assertEqual((await self.today()).json()["data"]["counts"]["in_progress"], 1)

    async def test_other_user_cannot_read_or_change_progress(self):
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.other}
        self.assertEqual((await self.today()).status_code, 403)
        self.assertEqual((await self.change(self.first_id, "in_progress", "todo")).status_code, 403)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.owner}
        self.assertEqual((await self.today()).json()["data"]["counts"]["todo"], 2)

    async def test_chat_tool_uses_runtime_owner_and_asks_when_plans_are_ambiguous(self):
        async def tool_call(owner, path_id=None):
            with patch("src.agent.task_tool.AsyncSessionLocal", self.sessions):
                result = await read_today_tasks.coroutine(
                    path_id=path_id, runtime=SimpleNamespace(context={"user_id": owner}),
                )
            return json.loads(result)

        found = await tool_call(self.owner)
        self.assertEqual(found["status"], "ok")
        self.assertEqual(found["data"]["suggestion"]["task_id"], str(self.first_id))
        self.assertEqual((await tool_call(self.other))["status"], "no_plan")
        self.assertEqual((await tool_call(self.other, str(self.path_id)))["status"], "not_found")

        async with self.sessions() as db:
            db.add(LearningPath(id=uuid.uuid4(), owner_id=self.owner, title="第二个计划"))
            await db.commit()
        multiple = await tool_call(self.owner)
        self.assertEqual(multiple["status"], "needs_selection")
        self.assertEqual(len(multiple["plans"]), 2)
        selected = await tool_call(self.owner, str(self.path_id))
        self.assertEqual(selected["status"], "ok")

    async def test_chat_agent_passes_trusted_runtime_owner_to_task_tool(self):
        class ToolFake(FakeMessagesListChatModel):
            def bind_tools(self, tools, **kwargs):
                return self

        model = ToolFake(responses=[
            AIMessage(content="", tool_calls=[{"name": "read_today_tasks", "args": {}, "id": "call-t5"}]),
            AIMessage(content="根据保存的任务继续处理。"),
        ])
        agent = create_agent(model=model, tools=[read_today_tasks],
                             context_schema=ChatAgentContext)
        with patch("src.agent.task_tool.AsyncSessionLocal", self.sessions), warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = await agent.ainvoke(
                {"messages": [{"role": "user", "content": "今天继续什么"}]},
                context={"user_id": self.owner, "system_prompt": "测试"},
            )
        self.assertFalse(any("Pydantic serializer warnings" in str(item.message) for item in caught))
        tool_messages = [message for message in result["messages"] if message.type == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertEqual(json.loads(tool_messages[0].content)["data"]["suggestion"]["task_id"],
                         str(self.first_id))


if __name__ == "__main__":
    unittest.main()
