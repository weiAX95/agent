"""真实 SDK、内存 SQLite 账本以及隔离 HTTP 上游的精确缓存验收。"""

import asyncio
import json
import os
import unittest
import uuid
from contextlib import asynccontextmanager
from unittest.mock import patch

import httpx
from langchain.agents import create_agent
from langchain_core.callbacks import UsageMetadataCallbackHandler
from langchain_core.messages import HumanMessage, ToolMessage
from sqlalchemy import func, select, update

import test_chat_storage as fixtures
from api.chat_storage import begin_turn, create_session
from api.models import GatewayModelCall, GatewayUsageEvent, User
from api.usage_attempt_sink import DatabaseAttemptSink
from src.agent import exact_cache as cache
from src.agent.chat_guardrails import GuardrailViolation
from src.agent.llm import get_llm
from src.agent.model_gateway import ModelGatewayConfig, build_model
from src.agent.model_routing import RunRoute
from src.agent.physical_transport import AsyncMeteredClient, MeteredRun, active_metered_run
from src.agent.tool_guard import ToolSession, active_tools
from src.agent.tool_policy import permissions_for


class ExactCacheTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.ChatStorageTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.ChatStorageTests.asyncSetUp(self)
        self.enterContext(patch.dict(os.environ, GATEWAY_EXACT_CACHE_TTL_SECONDS="30",
                                    GATEWAY_EXACT_CACHE_VERSION="test-v1",
                                    GATEWAY_TOOL_PERMISSIONS_JSON='{"*":["read_today_tasks"]}'))
        cache.clear_exact_cache()
        self.addCleanup(cache.clear_exact_cache)
        self.enterContext(patch("api.db.AsyncSessionLocal", self.factory))
        self.enterContext(patch("api.usage_attempt_sink.DatabaseAttemptSink",
                                return_value=DatabaseAttemptSink(async_sessions=self.factory)))
        self.enterContext(patch("src.agent.model_gateway.AsyncMeteredClient", side_effect=self._client))
        self.calls = 0
        self.answer = "安全回答"
        self.stop = "stop"
        self.complete = True
        self.tool = None
        self.profile = "primary"
        self.model = self._model()

    def _client(self, *args, **kwargs):
        client = AsyncMeteredClient(*args, **kwargs, transport=httpx.MockTransport(self.upstream))
        self.addAsyncCleanup(client.aclose)
        return client

    def _model(self, profile="primary", routed=False):
        model = build_model(ModelGatewayConfig(profile, "model-a", "https://one.invalid/v1",
                                               "offline-test", 5, 0, routed))
        self.addCleanup(model.http_client.close)
        return model

    def upstream(self, request):
        self.calls += 1
        base = {"id": "original-id", "created": 10, "model": "model-a"}
        usage = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
        message = {"role": "assistant", "content": self.answer}
        if self.tool:
            message["tool_calls"] = [self.tool]
        if json.loads(request.content)["stream"]:
            base["object"] = "chat.completion.chunk"
            events = [
                {**base, "choices": [{"index": 0, "delta": message, "finish_reason": None}]},
                {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": self.stop}]},
                {**base, "choices": [], "usage": usage},
            ]

            async def wire():
                for frame in events:
                    yield f"data: {json.dumps(frame)}\n\n".encode()
                if self.complete:
                    yield b"data: [DONE]\n\n"

            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=wire())
        return httpx.Response(200, json={**base, "object": "chat.completion", "usage": usage,
                                        "choices": [{"index": 0, "finish_reason": self.stop,
                                                     "message": message}]})

    @asynccontextmanager
    async def request(self, *, session=None, save=True):
        session = session or self.session
        owner = session.owner_id
        turn = await begin_turn(self.db, owner, session.id, uuid.uuid4(), "问题", self.profile)
        controller = await turn.start_run()
        tools = ToolSession(controller, session.id, permissions_for(owner), None)
        route = RunRoute(self.profile, controller.check_active)
        ctx = cache.begin_cache_turn()
        run = active_metered_run.set(MeteredRun(turn.run_id, owner, routing=route))
        tools_token = active_tools.set(tools)
        try:
            try:
                yield tools
            finally:
                active_tools.reset(tools_token)
                route.revoke()
            await turn.finish("completed" if save else "stopped", self.answer)
            if save:
                cache.publish_cache_turn(self.answer)
        finally:
            active_metered_run.reset(run)
            cache.end_cache_turn(ctx)

    async def invoke(self, prompt="问题", *, session=None, **kwargs):
        async with self.request(session=session):
            return await self.model.ainvoke(prompt, **kwargs)

    async def test_sdk_hit_creates_no_physical_usage_and_no_old_metadata(self):
        first = await self.invoke()
        usage = UsageMetadataCallbackHandler()
        second = await self.invoke(config={"callbacks": [usage]})
        self.assertEqual((first.content, second.content, self.calls), (self.answer, self.answer, 1))
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(usage.usage_metadata, {})
        self.assertIsNone(second.usage_metadata)
        self.assertNotIn("original-id", str(second))
        self.assertNotIn("token_usage", second.response_metadata)
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(GatewayModelCall)), 1)
        self.assertEqual(await self.db.scalar(select(func.count()).select_from(GatewayUsageEvent)), 2)

    async def test_explicit_stream_and_bound_agent_stream_both_hit(self):
        for _ in range(2):
            async with self.request():
                chunks = [chunk async for chunk in self.model.astream("问题")]
                self.assertEqual("".join(chunk.content for chunk in chunks), self.answer)
        self.assertEqual(self.calls, 1)
        self.assertTrue(all(chunk.usage_metadata is None for chunk in chunks))

        def read_today_tasks() -> str:
            """读取今日任务。"""
            raise AssertionError("不应执行工具")

        agent = create_agent(model=self.model, tools=[read_today_tasks])
        for _ in range(2):
            async with self.request():
                frames = [msg.content async for msg, _meta in agent.astream(
                    {"messages": [HumanMessage("问题")]}, stream_mode="messages", version="v1"
                )]
                self.assertEqual("".join(frames), self.answer)
        self.assertEqual(self.calls, 2)

    async def test_isolate_users_sessions_model_settings_and_permissions(self):
        await self.invoke()
        await self.invoke(session=await create_session(self.db, self.other, ""))
        await self.invoke(session=await create_session(self.db, self.owner, ""))
        await self.invoke(temperature=0.2)
        await self.invoke([("system", "不同上下文"), ("user", "问题")])
        await self.invoke(tools=[{"type": "function", "function": {"name": "read_today_tasks"}}])
        os.environ["GATEWAY_TOOL_PERMISSIONS_JSON"] = "{}"
        await self.invoke()
        os.environ["GATEWAY_EXACT_CACHE_VERSION"] = "test-v2"
        await self.invoke()
        os.environ["GATEWAY_GUARDRAIL_MODE"] = "buffer"
        await self.invoke()
        self.model = self._model()
        await self.invoke()
        self.profile = "secondary"
        self.model = self._model("secondary")
        await self.invoke()
        self.assertEqual(self.calls, 11)

    async def test_account_revocation_blocks_hit_without_fallback(self):
        await self.invoke()
        # 入口已准入，之后账号被停用。命中路径仍须独立检查最新权限。
        async with self.request(save=False):
            await self.db.execute(update(User).where(User.id == self.owner).values(is_active=False))
            await self.db.commit()
            with self.assertRaises(PermissionError):
                await self.model.ainvoke("问题")
        self.assertEqual(self.calls, 1)

    async def test_permission_changed_while_checking_hit_stops_return(self):
        await self.invoke()
        authorize = cache._authorize_hit

        async def revoke(session, profile):
            await authorize(session, profile)
            os.environ["GATEWAY_TOOL_PERMISSIONS_JSON"] = "{}"

        with patch.object(cache, "_authorize_hit", side_effect=revoke):
            with self.assertRaises(PermissionError):
                await self.invoke()
        self.assertEqual(self.calls, 1)

    async def test_revalidate_hit_and_do_not_keep_oversized_answers(self):
        self.answer = "一" * 11000
        await self.invoke()
        self.assertEqual(len(cache._entries), 0)
        self.answer = "安全回答"
        await self.invoke()
        with cache._lock:
            key = next(iter(cache._entries))
            expiry, _ = cache._entries[key]
            cache._entries[key] = (expiry, "Bearer " + "a" * 24)
        with self.assertRaises(GuardrailViolation):
            await self.invoke()
        self.assertEqual(self.calls, 2)

    async def test_pending_stopped_or_invalidated_candidates_never_publish(self):
        async with self.request(save=False):
            await self.model.ainvoke("问题")
        async with self.request():
            await self.model.ainvoke("问题")
            get_llm.cache_clear()
        async with self.request() as tools:
            await self.model.ainvoke("问题")
            tools.counts["total"] += 1
        async with self.request():
            await self.model.ainvoke("问题")
            self.answer = "业务校正"
        await self.invoke()
        self.assertEqual(self.calls, 5)

    async def test_guards_tool_calls_state_and_untrusted_content_bypass(self):
        self.tool = {"id": "c1", "type": "function", "function": {"name": "read_today_tasks",
                                                                  "arguments": "{}"}}
        for _ in range(2):
            self.assertTrue((await self.invoke()).tool_calls)
        self.tool = None
        for _ in range(2):
            await self.invoke([ToolMessage(content="private", tool_call_id="c1"), HumanMessage("问题")])
            await self.invoke(store=True)
            await self.invoke("Bearer " + "a" * 20)
            async with self.request() as tools:
                tools.private_access = True
                await self.model.ainvoke("问题")
        self.answer = "Bearer " + "b" * 20
        await self.invoke()
        await self.invoke()
        self.assertEqual(self.calls, 12)
        self.assertEqual(len(cache._entries), 0)

    async def test_stream_requires_stop_sentinel_and_normal_consumption(self):
        for self.stop, self.complete in [("length", True), ("stop", False), (None, True)]:
            async with self.request():
                async for _ in self.model.astream("问题"):
                    pass
        self.stop, self.complete = "stop", True
        # LangChain 会异步关闭内层迭代器。等到账本提交取消状态之后才能销毁测试库。
        cancelled = asyncio.Event()
        sink = self.model.http_async_client.sink
        finish = sink.afinish

        async def observe(call_id, status):
            await finish(call_id, status)
            if status == "cancelled":
                cancelled.set()

        with patch.object(sink, "afinish", side_effect=observe):
            async with self.request(save=False):
                stream = self.model.astream("问题")
                await anext(stream)
                await stream.aclose()
                await asyncio.wait_for(cancelled.wait(), 3)
        self.assertEqual(len(cache._entries), 0)

    async def test_lru_expiry_and_default_disable(self):
        with patch.object(cache, "_MAX_ENTRIES", 2):
            await self.invoke("first")
            await self.invoke("second")
            await self.invoke("first")
            await self.invoke("third")
            await self.invoke("second")
            self.assertEqual((len(cache._entries), self.calls), (2, 4))
            with cache._lock:
                key = next(reversed(cache._entries))
                cache._entries[key] = (0, self.answer)
            await self.invoke("second")
            self.assertEqual(self.calls, 5)
        os.environ.pop("GATEWAY_EXACT_CACHE_TTL_SECONDS")
        self.assertIsNone(cache.cache_settings())
        await self.invoke("second")
        self.assertEqual(self.calls, 6)

    async def test_missing_auth_or_routing_never_serves_cache(self):
        await self.invoke()
        await self.model.ainvoke("问题")
        self.model = self._model(routed=True)
        await self.invoke()
        await self.invoke()
        self.assertEqual(self.calls, 4)

    def test_invalid_configuration_rejected(self):
        for ttl, version in (("1", ""), ("-1", "v1"), ("301", "v1"), ("foo", "v1"), ("15", "!!")):
            with self.subTest(ttl=ttl), patch.dict(os.environ, GATEWAY_EXACT_CACHE_TTL_SECONDS=ttl,
                                                   GATEWAY_EXACT_CACHE_VERSION=version):
                with self.assertRaises(ValueError):
                    cache.cache_settings()

    async def _post_chat(self, *, session=None, outcome="done", clock="00:00:00", with_history=False,
                         staged=None):
        """走正式 POST 处理器。固定可控的系统提示，确保只有完全相同的模型请求能命中。"""
        from chat_api_fixture import MemoryLockPool, make_app

        session = session or self.session

        async def chat_stream(*, agent, message, callbacks, on_token, **_kwargs):
            prompt = [("system", f"当前时间 2026-12-31 {clock}")]
            if with_history:
                prompt.extend([("user", "上次问题"), ("assistant", "上次回答")])
            prompt.append(("user", message))
            answer = ""
            async for chunk in agent.astream(prompt, config={"callbacks": callbacks}):
                if chunk.content:
                    await on_token(chunk.content)
                    answer += chunk.content
            # 上游已成功并给出完整结束帧，此后仍有可能失败或取消。
            if staged is not None:
                staged.set_result(bool(cache._turn.get().candidate))
                await asyncio.Event().wait()
            if outcome == "failure":
                raise RuntimeError("模拟回答后处理失败")
            if outcome == "cancel":
                raise asyncio.CancelledError
            return ("stopped" if outcome == "stop" else "done", answer,
                    "failed" if outcome == "memory_failure" else "skipped")

        app = make_app(self.factory, MemoryLockPool(), chat_stream)
        app.state.agents = {self.profile: self.model}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/chat", headers={"x-test-user": str(session.owner_id)}, json={
                "session_id": str(session.id), "request_id": str(uuid.uuid4()),
                "message": "问题", "model_profile": self.profile,
            })
        self.assertEqual(response.status_code, 200)
        return response.text

    async def test_http_only_publish_after_commit_and_skip_new_physical_usage(self):
        from api.chat_storage import ChatTurn
        from api.models import AgentRun

        finish = ChatTurn.finish
        observations = []

        async def observe(turn, *args, **kwargs):
            observations.append(len(cache._entries))
            result = await finish(turn, *args, **kwargs)
            observations.append(len(cache._entries))
            return result

        with patch.object(ChatTurn, "finish", observe):
            first = await self._post_chat()
        self.assertEqual(observations, [0, 0])
        self.assertEqual(len(cache._entries), 1)
        self.answer = "额外物理调用才会收到此文本"
        second = await self._post_chat()
        for body in (first, second):
            self.assertIn("event: done", body)
            self.assertIn("安全回答", body)
            self.assertNotIn(self.answer, body)
        self.assertEqual(self.calls, 1)
        async with self.factory() as reader:
            runs = (await reader.scalars(select(AgentRun))).all()
            self.assertEqual(len({run.request_id for run in runs}), 2)
            self.assertTrue(all(run.status == "succeeded" for run in runs))
            call = (await reader.scalars(select(GatewayModelCall))).one()
            self.assertEqual(call.status, "succeeded")
            receipts = (await reader.scalars(select(GatewayUsageEvent))).all()
            self.assertCountEqual([(r.call_id, r.source, r.input_tokens, r.output_tokens) for r in receipts],
                                  [(call.id, "transport", None, None), (call.id, "provider", 7, 2)])

    async def test_http_permission_account_clock_and_history_misses(self):
        self.assertIn("安全回答", await self._post_chat())
        self.assertEqual(len(cache._entries), 1)
        other = await create_session(self.db, self.other, "")
        self.answer = "另一账号回答"
        self.assertIn(self.answer, await self._post_chat(session=other))
        self.answer = "时间不同"
        self.assertIn(self.answer, await self._post_chat(clock="00:00:01"))
        self.answer = "历史不同"
        self.assertIn(self.answer, await self._post_chat(with_history=True))
        os.environ["GATEWAY_TOOL_PERMISSIONS_JSON"] = "{}"
        self.answer = "权限变化"
        self.assertIn(self.answer, await self._post_chat())
        self.assertEqual(self.calls, 5)

    async def test_http_failure_stop_cancel_and_memory_failure_never_publish(self):
        for outcome, terminal in (("failure", "error"), ("stop", "stopped"),
                                  ("memory_failure", "done"), ("cancel", "error")):
            with self.subTest(outcome=outcome):
                body = await self._post_chat(outcome=outcome)
                self.assertIn("event: " + terminal, body)
                self.assertEqual(len(cache._entries), 0)
        self.assertEqual(self.calls, 4)

    async def test_http_failed_terminal_transaction_never_publishes(self):
        from api.chat_storage import ChatTurn

        finish = ChatTurn.finish

        async def fail_completed(turn, status, *args, **kwargs):
            if status == "completed":
                raise RuntimeError("模拟终态保存失败")
            return await finish(turn, status, *args, **kwargs)

        with patch.object(ChatTurn, "finish", fail_completed), self.assertLogs("api.chat_stream", "ERROR"):
            body = await self._post_chat()
        self.assertIn("event: error", body)
        self.assertIn("SAVE_FAILED", body)
        self.assertEqual(len(cache._entries), 0)

    async def test_http_disconnect_after_model_completion_discards_candidate(self):
        staged = asyncio.get_running_loop().create_future()
        active = asyncio.create_task(self._post_chat(staged=staged))
        try:
            self.assertTrue(await asyncio.wait_for(staged, 5))
            self.assertEqual(len(cache._entries), 0)
        finally:
            active.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(active, 5)
        self.assertEqual(self.calls, 1)
        self.assertEqual(len(cache._entries), 0)
