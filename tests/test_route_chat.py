"""离线串联聊天 HTTP/SSE、真实模型 SDK 和 SQLite 物理调用账本。"""

import json
import os
import unittest
import uuid
from unittest.mock import patch

import httpx
from sqlalchemy import select

from api.models import AgentRun, ChatMessage, GatewayModelCall, GatewayUsageEvent
from api.usage_attempt_sink import DatabaseAttemptSink
from chat_api_fixture import MemoryLockPool, make_app
from src.agent.model_gateway import ModelGatewayConfig, build_model
from src.agent.model_routing import reset_breakers
from src.agent.physical_transport import AsyncMeteredClient
import test_chat_storage as fixtures


class ChatRouteTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.ChatStorageTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.ChatStorageTests.asyncSetUp(self)
        reset_breakers()
        self.addCleanup(reset_breakers)
        self.sent = []
        self.request_id = uuid.uuid4()
        profiles = {
            "default": {"base_url": "https://primary.invalid/v1", "model": "model-a",
                        "api_key_env": "A_KEY", "compatibility_group": "chat",
                        "fallback_profile": "backup"},
            "backup": {"base_url": "https://backup.invalid/v1", "model": "model-b",
                       "api_key_env": "B_KEY", "compatibility_group": "chat"},
        }
        env = {"MODEL_UPSTREAMS_JSON": json.dumps(profiles), "MODEL_MAX_RETRIES": "0",
               "A_KEY": "test-primary", "B_KEY": "test-backup"}

        def metered_client(*args, **kwargs):
            client = AsyncMeteredClient(*args, **kwargs, transport=httpx.MockTransport(self.upstream))
            self.addAsyncCleanup(client.aclose)
            return client

        # 仅替换外网、数据库连接工厂，保留真实 SDK、HTTP 传输计量和用量解析。
        sink = DatabaseAttemptSink(async_sessions=self.factory)
        with (patch.dict(os.environ, env),
              patch("api.usage_attempt_sink.DatabaseAttemptSink", return_value=sink),
              patch("src.agent.model_gateway.AsyncMeteredClient", side_effect=metered_client)):
            self.llm = build_model(ModelGatewayConfig.from_env("default"))
        self.addCleanup(self.llm.http_client.close)
        self.addCleanup(self.llm._backup.http_client.close)

    def upstream(self, request):
        payload = json.loads(request.content)
        self.sent.append((str(request.url), request.headers["authorization"], payload["model"]))
        if request.url.host == "primary.invalid":
            return httpx.Response(429, json={"error": {"type": "rate_limit_error",
                                                      "message": "private-upstream-message"}})
        # 真正由 SDK 解析备用档位的 SSE，末尾的独立 usage 块须归属第二次物理调用。
        base = {"id": "chatcmpl-test", "object": "chat.completion.chunk",
                "created": 100, "model": "model-b"}
        frames = [
            {**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": "备用回答"},
                                  "finish_reason": None}]},
            {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {**base, "choices": [], "usage": {"prompt_tokens": 7, "completion_tokens": 4,
                                              "total_tokens": 11}},
        ]
        async def wire():
            for frame in frames:
                yield f"data: {json.dumps(frame)}\n\n".encode()
            yield b"data: [DONE]\n\n"

        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=wire())

    async def post_and_replay(self, *, prefix=""):
        async def chat_stream(*, message, agent, on_token, callbacks, **_kwargs):
            # 其它节点在首次模型调用前也可能向下游输出，此时禁止透明切换。
            if prefix:
                await on_token(prefix)
            answer = prefix
            async for chunk in agent.astream(message, config={"callbacks": callbacks}):
                if chunk.content:
                    await on_token(chunk.content)
                    answer += chunk.content
            return "done", answer

        app = make_app(self.factory, MemoryLockPool(), chat_stream)
        app.state.agents = {"default": self.llm, "backup": self.llm._backup}
        payload = {"session_id": str(self.session.id), "request_id": str(self.request_id),
                   "model_profile": "default", "message": "离线问题"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"x-test-user": str(self.owner)}) as client:
            first = await client.post("/api/chat", json=payload)
            attempts = list(self.sent)
            replay = await client.post("/api/chat", json=payload)
            conflict = await client.post("/api/chat", json={**payload, "model_profile": "backup"})
        self.assertEqual(self.sent, attempts)
        self.assertEqual((first.status_code, replay.status_code, conflict.status_code), (200, 200, 409))
        self.assertIn('"replayed": true', replay.text)
        self.assertNotIn("event: token", replay.text)
        self.assertNotIn("private-upstream-message", first.text + replay.text)
        return first.text, replay.text

    async def test_fallback_sse_attempts_and_replay(self):
        first, replay = await self.post_and_replay()
        self.assertEqual(first.count("event: token"), 1)
        for body in (first, replay):
            self.assertIn("event: done", body)
            self.assertIn('"answer": "备用回答"', body)
        self.assertEqual(self.sent, [
            ("https://primary.invalid/v1/chat/completions", "Bearer test-primary", "model-a"),
            ("https://backup.invalid/v1/chat/completions", "Bearer test-backup", "model-b"),
        ])
        async with self.factory() as db:
            run = (await db.scalars(select(AgentRun))).one()
            self.assertEqual((run.request_id, run.status), (self.request_id, "succeeded"))
            answer = await db.get(ChatMessage, run.assistant_message_id)
            self.assertEqual((answer.model_profile, answer.content), ("default", "备用回答"))
            calls = (await db.scalars(select(GatewayModelCall).order_by(GatewayModelCall.model))).all()
            self.assertEqual([(c.model, c.status) for c in calls],
                             [("model-a", "failed"), ("model-b", "succeeded")])
            self.assertNotEqual(calls[0].id, calls[1].id)
            self.assertTrue(all(c.run_id == run.id and c.owner_id == self.owner for c in calls))
            receipts = (await db.scalars(select(GatewayUsageEvent))).all()
            self.assertCountEqual(
                [(r.call_id, r.source, r.status, r.input_tokens, r.output_tokens) for r in receipts],
                [(calls[0].id, "transport", "failed", None, None),
                 (calls[1].id, "transport", "succeeded", None, None),
                 (calls[1].id, "provider", "succeeded", 7, 4)],
            )

    async def test_preceding_token_seals_route_even_on_first_sdk_call(self):
        with self.assertLogs("api.chat_stream", level="ERROR") as logs:
            first, replay = await self.post_and_replay(prefix="已输出")
        self.assertNotIn("private-upstream-message", str(logs.output))
        self.assertIn('"content": "已输出"', first)
        for body in (first, replay):
            self.assertIn("event: error", body)
            self.assertIn('"code": "MODEL_RATE_LIMITED"', body)
            self.assertNotIn("备用回答", body)
        self.assertEqual(self.sent, [
            ("https://primary.invalid/v1/chat/completions", "Bearer test-primary", "model-a"),
        ])
        async with self.factory() as db:
            run = (await db.scalars(select(AgentRun))).one()
            call = (await db.scalars(select(GatewayModelCall))).one()
            self.assertEqual((run.status, call.run_id, call.model, call.status),
                             ("failed", run.id, "model-a", "failed"))
