"""HTTP schema, dependency lifetime, ownership and request-id regressions."""

import asyncio
import json
import unittest
import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from api.models import AgentRun, ChatLog, ChatMessage, ChatSession
from api.redis_admission import AdmissionDenied
from chat_api_fixture import MemoryLockPool, make_app
import test_chat_storage as fixtures


class ChatApiTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.ChatStorageTests.asyncSetUp
    asyncTearDown = fixtures.ChatStorageTests.asyncTearDown

    async def check_terminal_after_admission_rollback(self, model_status):
        expected_event = "done" if model_status == "done" else "stopped"
        expected_message = "completed" if model_status == "done" else "stopped"
        expected_run = "succeeded" if model_status == "done" else "cancelled"
        memory_status = "unchanged" if model_status == "done" else "skipped"
        answer = "已提交的完整回答" if model_status == "done" else "已提交的部分回答"
        finishing, allow_finish = asyncio.Event(), asyncio.Event()
        timeline, cleanup_run_states, model_calls = [], [], []
        pool = MemoryLockPool()

        class Admission:
            async def admit(self, _db, _run_id, _owner_id, _timeout):
                timeline.append("admit")

            async def after_execution(self, db, run_id, _owner_id):
                timeline.append("cleanup_started")
                # A real SELECT begins the transaction, just as production cleanup
                # reads the terminal Run before rollback. Rollback expires the
                # request session's loaded assistant even with expire_on_commit=False.
                run = await db.scalar(select(AgentRun).where(AgentRun.id == run_id))
                cleanup_run_states.append(run.status)
                await db.rollback()
                timeline.append("cleanup_rolled_back")
                finishing.set()
                await allow_finish.wait()
                timeline.append("cleanup_finished")

        async def model(**kwargs):
            model_calls.append(kwargs["request_id"] if "request_id" in kwargs else kwargs["session_id"])
            timeline.append("model")
            await kwargs["on_token"](answer)
            return model_status, answer, memory_status

        app = make_app(self.factory, pool, model, Admission())

        async def observed_app(scope, receive, send):
            async def observed_send(message):
                if message["type"] == "http.response.body":
                    body = message.get("body", b"").decode("utf-8")
                    for name in ("done", "stopped", "error"):
                        if body.startswith("event: " + name + "\n"):
                            timeline.append("sse:" + name)
                await send(message)
            await app(scope, receive, observed_send)

        request_id = uuid.uuid4()
        payload = {"session_id": str(self.session.id), "request_id": str(request_id), "message": "问题"}
        async with AsyncClient(transport=ASGITransport(app=observed_app), base_url="http://test") as client:
            request = asyncio.create_task(client.post(
                "/api/chat", headers={"x-test-user": str(self.owner)}, json=payload,
            ))
            try:
                await asyncio.wait_for(finishing.wait(), 2)
                self.assertFalse(request.done())
                self.assertFalse(any(step.startswith("sse:") for step in timeline))
                async with self.factory() as reader:
                    stored_message = await reader.scalar(select(ChatMessage).where(
                        ChatMessage.request_id == request_id, ChatMessage.role == "assistant"))
                    stored_run = await reader.scalar(select(AgentRun).where(AgentRun.request_id == request_id))
                    self.assertEqual((stored_message.status, stored_message.content, stored_message.memory_status),
                                     (expected_message, answer, memory_status))
                    self.assertEqual(stored_run.status, expected_run)
            finally:
                allow_finish.set()
                response = await asyncio.wait_for(request, 2)

        self.assertEqual(response.status_code, 200)
        terminal = []
        for frame in response.text.split("\n\n"):
            name = next((line.removeprefix("event: ") for line in frame.splitlines()
                         if line.startswith("event: ")), None)
            if name in {"done", "stopped", "error"}:
                data = next(line.removeprefix("data: ") for line in frame.splitlines()
                            if line.startswith("data: "))
                terminal.append((name, json.loads(data)))
        self.assertEqual([(name, data.get("code")) for name, data in terminal], [(expected_event, None)])
        result = terminal[0][1]
        self.assertEqual(result["request_id"], str(request_id))
        self.assertEqual(result["session_id"], payload["session_id"])
        self.assertEqual(result["memory_status"], memory_status)
        expected_answer = answer + ("\n\n[本轮已停止生成]" if model_status == "stopped" else "")
        self.assertEqual(result["answer"], expected_answer)
        self.assertEqual(cleanup_run_states, [expected_run])
        self.assertLess(timeline.index("cleanup_finished"), timeline.index("sse:" + expected_event))
        self.assertEqual(len(model_calls), 1)
        self.assertEqual((pool.keys, pool.borrowed), (set(), 0))
        async with self.factory() as reader:
            message = await reader.get(ChatMessage, uuid.UUID(result["message_id"]))
            run = await reader.scalar(select(AgentRun).where(AgentRun.request_id == request_id))
            log = await reader.get(ChatLog, uuid.UUID(result["chat_log_id"]))
            self.assertEqual((message.status, message.content, run.status),
                             (expected_message, answer, expected_run))
            self.assertEqual(log.answer, result["answer"])

    async def test_completed_terminal_survives_admission_cleanup_rollback(self):
        await self.check_terminal_after_admission_rollback("done")

    async def test_stopped_terminal_survives_admission_cleanup_rollback(self):
        await self.check_terminal_after_admission_rollback("stopped")

    async def test_gateway_admission_precedes_model_and_finalizes_after_run(self):
        steps = []
        finishing = asyncio.Event()
        allow_finish = asyncio.Event()

        class Admission:
            async def admit(self, _db, _run_id, _owner_id, _timeout):
                steps.append("admit")

            async def after_execution(self, _db, _run_id, _owner_id):
                finishing.set()
                await allow_finish.wait()
                steps.append("finish")

        async def model(**_kwargs):
            steps.append("model")
            return "done", "回答"

        app = make_app(self.factory, MemoryLockPool(), model, Admission())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            request = asyncio.create_task(client.post(
                "/api/chat", headers={"x-test-user": str(self.owner)},
                json={"session_id": str(self.session.id), "request_id": str(uuid.uuid4()),
                      "message": "问题"},
            ))
            try:
                await asyncio.wait_for(finishing.wait(), 2)
                self.assertFalse(request.done())
            finally:
                allow_finish.set()
            result = await asyncio.wait_for(request, 2)
        self.assertIn("event: done", result.text)
        self.assertEqual(steps, ["admit", "model", "finish"])

    async def test_gateway_denial_prevents_model_call(self):
        calls = []

        class Admission:
            async def admit(self, _db, _run_id, _owner_id, _timeout):
                raise AdmissionDenied("GATEWAY_RPM_EXCEEDED")

            async def after_execution(self, *_args):
                calls.append("finish")

        async def model(**_kwargs):
            calls.append("model")
            return "done", "回答"

        app = make_app(self.factory, MemoryLockPool(), model, Admission())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            payload = {"session_id": str(self.session.id), "request_id": str(uuid.uuid4()),
                       "message": "问题"}
            result = await client.post(
                "/api/chat", headers={"x-test-user": str(self.owner)},
                json=payload,
            )
            replay = await client.post(
                "/api/chat", headers={"x-test-user": str(self.owner)}, json=payload,
            )
        self.assertIn('"code": "GATEWAY_RPM_EXCEEDED"', result.text)
        self.assertIn('"code": "GATEWAY_RPM_EXCEEDED"', replay.text)
        self.assertIn("请求过于频繁", replay.text)
        self.assertEqual(calls, [])

    async def test_create_validation_authorization_and_replay_over_http(self):
        calls = []
        pool = MemoryLockPool()

        async def model(**kwargs):
            calls.append(kwargs)
            self.assertTrue(pool.keys)  # Lock still held after message reservation committed.
            async with self.factory() as db:
                rows = (await db.scalars(select(ChatMessage))).all()
                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[1].status, "streaming")
            await kwargs["on_token"]("回复")
            return "done", "完整回复"

        app = make_app(self.factory, pool, model)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            self.assertEqual((await client.post("/chat", json={})).status_code, 404)
            self.assertEqual((await client.post("/api/sessions", json={})).status_code, 401)
            headers = {"x-test-user": str(self.owner)}
            self.assertEqual((await client.post("/api/sessions", headers=headers, json={"owner_id": str(self.other)})).status_code, 422)
            created = await client.post("/api/sessions", headers=headers, json={"title": "测试"})
            self.assertEqual(created.status_code, 201)
            sid = created.json()["data"]["id"]
            request = {"session_id": sid, "request_id": str(uuid.uuid4()), "message": "你好"}
            forbidden = await client.post("/api/chat", headers={"x-test-user": str(self.other)}, json=request)
            self.assertEqual(forbidden.status_code, 404)
            self.assertEqual(calls, [])
            invalid = dict(request); invalid.pop("request_id")
            self.assertEqual((await client.post("/api/chat", headers=headers, json=invalid)).status_code, 422)
            result = await client.post("/api/chat", headers=headers, json=request)
            self.assertEqual(result.status_code, 200)
            self.assertIn("event: done", result.text)
            self.assertEqual(pool.keys, set())
            replay = await client.post("/api/chat", headers=headers, json=request)
            self.assertIn('"replayed": true', replay.text)
            self.assertEqual(len(calls), 1)
            request["message"] = "不同正文"
            self.assertEqual((await client.post("/api/chat", headers=headers, json=request)).status_code, 409)
            self.assertEqual(pool.keys, set())
            self.assertEqual(pool.borrowed, 0)

    async def test_overlapping_requests_are_rejected_and_lock_released_after_stream(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = 0
        pool = MemoryLockPool()

        async def model(**kwargs):
            nonlocal calls
            calls += 1
            started.set()
            await finish.wait()
            return "done", "回答"

        app = make_app(self.factory, pool, model)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            headers = {"x-test-user": str(self.owner)}
            request = {"session_id": str(self.session.id), "request_id": str(uuid.uuid4()), "message": "问题"}
            active = asyncio.create_task(client.post("/api/chat", headers=headers, json=request))
            try:
                await asyncio.wait_for(started.wait(), 2)
                duplicate = await client.post("/api/chat", headers=headers, json=request)
                self.assertEqual(duplicate.status_code, 409)
                self.assertEqual(calls, 1)
            finally:
                finish.set()
                result = await asyncio.wait_for(active, 2)
            self.assertIn("event: done", result.text)
            self.assertEqual(pool.keys, set())
            request["request_id"] = str(uuid.uuid4())
            self.assertEqual((await client.post("/api/chat", headers=headers, json=request)).status_code, 200)
            self.assertEqual(calls, 2)
            self.assertEqual(pool.keys, set())
            self.assertEqual(pool.borrowed, 0)

    async def test_http_disconnect_releases_lock_after_stopped_result_is_saved(self):
        started = asyncio.Event()
        pool = MemoryLockPool()

        async def model(**kwargs):
            await kwargs["on_token"]("部分内容")
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "stopped", "部分内容"

        app = make_app(self.factory, pool, model)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            active = asyncio.create_task(client.post(
                "/api/chat", headers={"x-test-user": str(self.owner)},
                json={"session_id": str(self.session.id), "request_id": str(uuid.uuid4()), "message": "问题"},
            ))
            await asyncio.wait_for(started.wait(), 2)
            active.cancel()
            try:
                await asyncio.wait_for(active, 2)
            except asyncio.CancelledError:
                pass
        self.assertEqual(pool.keys, set())
        self.assertEqual(pool.borrowed, 0)
        async with self.factory() as db:
            row = await db.scalar(select(ChatMessage).where(ChatMessage.role == "assistant"))
            self.assertEqual((row.status, row.content), ("stopped", "部分内容"))


class LockCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def check_broken_connection(self, fail_fetch):
        from contextlib import asynccontextmanager
        from types import SimpleNamespace
        from api.chat_storage import session_execution_lock

        events = []

        class Connection:
            async def execute(self, statement, _params):
                if "pg_try_advisory_lock" in statement:
                    async def fetchone():
                        if fail_fetch:
                            raise OSError("lost acquisition response")
                        return {"acquired": True}
                    return SimpleNamespace(fetchone=fetchone)
                raise OSError("lost unlock response")

            async def close(self):
                events.append("closed")

        @asynccontextmanager
        async def connection():
            try:
                yield Connection()
            finally:
                events.append("returned")

        with self.assertRaises(OSError):
            async with session_execution_lock(SimpleNamespace(connection=connection), uuid.uuid4(), uuid.uuid4()):
                events.append("executed")
        self.assertEqual(events[-2:], ["closed", "returned"])

    async def test_lost_acquire_response_closes_connection_before_pool_return(self):
        await self.check_broken_connection(True)

    async def test_unlock_failure_closes_connection_before_pool_return(self):
        await self.check_broken_connection(False)


if __name__ == "__main__":
    unittest.main()
