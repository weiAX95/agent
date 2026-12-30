"""通过真实 LangChain 和 OpenAI SDK 向本地替身注入上游故障。"""

import asyncio
import json
import os
import unittest
import uuid
from unittest.mock import patch
from threading import Event

import httpx
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage

from src.agent.model_gateway import (
    ModelGatewayConfig, available_profiles, build_model, classify_model_error, route_health,
)
from src.agent.model_routing import RouteUnavailable, RunRoute, breaker_for, reset_breakers
from src.agent.physical_transport import (
    AsyncMeteredClient, MeteredClient, MeteredRun, active_metered_run,
)
from test_physical_transport import Sink


def entries():
    return {
        "one": {"model": "small", "base_url": "https://one.invalid/v1", "api_key_env": "ONE_KEY",
                "compatibility_group": "tools-v1", "fallback_profile": "two"},
        "two": {"model": "large", "base_url": "https://two.invalid/v1", "api_key_env": "TWO_KEY",
                "compatibility_group": "tools-v1"},
    }


def environment():
    return {"MODEL_UPSTREAMS_JSON": json.dumps(entries()), "MODEL_MAX_RETRIES": "0",
            "MODEL_DEFAULT_PROFILE": "one", "ONE_KEY": "key-one", "TWO_KEY": "key-two",
            "OPENAI_MODEL": "", "OPENAI_BASE_URL": "", "OPENAI_CUSTOM_HEADERS": "",
            "OPENAI_ORG_ID": "one-org", "OPENAI_PROJECT_ID": "one-project"}


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, environment()))

    def test_route_opt_in_and_privacy(self):
        config = ModelGatewayConfig.from_env()
        self.assertEqual(config.fallback.model, "large")
        self.assertNotIn("key-one", repr(config))
        self.assertNotIn("key-two", repr(config))
        self.assertEqual(available_profiles(), [{"id": "one", "model": "small", "fallback_profile": "two"},
                                                {"id": "two", "model": "large"}])
        plain = entries()
        del plain["one"]["fallback_profile"]
        os.environ.update(MODEL_UPSTREAMS_JSON=json.dumps(plain), MODEL_MAX_RETRIES="2")
        self.assertFalse(ModelGatewayConfig.from_env().routed)
        self.assertEqual(route_health(), [])
        self.assertEqual(available_profiles()[0], {"id": "one", "model": "small"})

    def test_invalid_combinations_fail_at_config_time(self):
        for key, fields in (
            ("one", {"fallback_profile": "one"}), ("one", {"fallback_profile": "missing"}),
            ("one", {"fallback_profile": []}), ("one", {"compatibility_group": ""}),
            ("two", {"compatibility_group": "other"}), ("two", {"model": "small"}),
            ("two", {"base_url": "http://two.invalid"}), ("two", {"base_url": "https://x:y@host"}),
            ("two", {"fallback_profile": "one"}), ("two", {"api_key_env": "ABSENT_KEY_981"}),
        ):
            with self.subTest(key=key, fields=fields):
                profiles = entries()
                profiles[key].update(fields)
                os.environ["MODEL_UPSTREAMS_JSON"] = json.dumps(profiles)
                with self.assertRaises(ValueError):
                    ModelGatewayConfig.from_env()
        os.environ.update(MODEL_UPSTREAMS_JSON=json.dumps(entries()), OPENAI_CUSTOM_HEADERS="X-Api-Key: shared")
        with self.assertRaises(ValueError):
            ModelGatewayConfig.from_env()
        os.environ.update(MODEL_MAX_RETRIES="1", OPENAI_CUSTOM_HEADERS="")
        with self.assertRaises(ValueError):
            ModelGatewayConfig.from_env()
        os.environ.update(MODEL_UPSTREAMS_JSON='{"one": {}, "one": {}}')
        with self.assertRaises(ValueError):
            available_profiles()


def rejection(status=429, **extra):
    return httpx.Response(status, json={"error": {"message": "sensitive-upstream-text",
                                                  "type": "rate_limit_error"}, **extra})


def complete(model="large"):
    return httpx.Response(200, json={
        "id": "test", "model": model, "object": "chat.completion",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    })


def chunk(model="large"):
    event = {"id": "test", "model": model, "object": "chat.completion.chunk",
             "choices": [{"index": 0, "delta": {"content": "yes", "role": "assistant"},
                          "finish_reason": None}]}
    return b"data: " + json.dumps(event).encode() + b"\n\n"


class BrokenStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield chunk("small")
        raise httpx.ReadError("interrupted")


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        reset_breakers()
        self.enterContext(patch.dict(os.environ, environment()))
        self.sink = Sink()
        self.calls = []
        self.replies = []
        self.route = RunRoute("one", lambda: None)
        self.token = active_metered_run.set(MeteredRun(uuid.uuid4(), uuid.uuid4(), routing=self.route))
        self.enterContext(patch("api.usage_attempt_sink.DatabaseAttemptSink", return_value=self.sink))

        def send(request):
            self.calls.append(request)
            item = self.replies.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        for client in (MeteredClient, AsyncMeteredClient):
            self.enterContext(patch("src.agent.model_gateway." + client.__name__,
                                    lambda *args, cls=client: cls(*args, transport=httpx.MockTransport(send))))
        self.model = build_model(ModelGatewayConfig.from_env())

    async def asyncTearDown(self):
        active_metered_run.reset(self.token)
        reset_breakers()
        for model in (self.model, self.model._backup):
            model.root_client.close()
            await model.root_async_client.close()

    def switch_run(self, check=lambda: None):
        self.route = RunRoute("one", check)
        active_metered_run.set(MeteredRun(uuid.uuid4(), uuid.uuid4(), routing=self.route))

    def test_sync_429_preserves_tools_and_meters_actual_models(self):
        self.replies = [rejection(), complete(), complete()]
        self.model.root_client._client.cookies.set("private", "one-only")
        with self.assertLogs("src.agent.model_routing", "INFO") as logs:
            bound = self.model.bind_tools([{"type": "function", "function": {
                "name": "lookup", "parameters": {"type": "object", "properties": {}},
            }}])
            self.assertEqual(bound.invoke("private-user-input").content, "ok")
            self.assertEqual(self.model.invoke("again").content, "ok")
        self.assertIn("reason=http_429", str(logs.output))
        self.assertIn("reason=pinned", str(logs.output))
        for secret in ["private-user-input", "sensitive-upstream-text", "key-one", "key-two", ".invalid"]:
            self.assertNotIn(secret, str(logs.output))
        self.assertEqual([req.url.host for req in self.calls], ["one.invalid", "two.invalid", "two.invalid"])
        first, second = self.calls[:2]
        self.assertEqual(first.headers["authorization"], "Bearer key-one")
        self.assertEqual(second.headers["authorization"], "Bearer key-two")
        self.assertNotIn("cookie", second.headers)
        for req in self.calls:
            self.assertNotIn("openai-organization", req.headers)
            self.assertNotIn("openai-project", req.headers)
        self.assertEqual(json.loads(second.content), {**json.loads(first.content), "model": "large"})
        self.assertEqual([row[-1] for row in self.sink.started], ["small", "large", "large"])
        self.assertEqual(len({row[0] for row in self.sink.started}), 3)
        self.assertEqual([row[-1] for row in self.sink.finished], ["failed", "succeeded", "succeeded"])

    async def test_async_503_and_sync_memory_share_choice(self):
        self.replies = [rejection(503), complete(), complete()]
        self.assertEqual((await self.model.ainvoke("first")).content, "ok")
        response = await asyncio.to_thread(self.model.invoke, "memory")
        self.assertEqual(response.content, "ok")
        self.assertEqual([row[-1] for row in self.sink.started], ["small", "large", "large"])

    def test_sync_stream_429_before_first_chunk(self):
        self.replies = [rejection(), httpx.Response(200, headers={"content-type": "text/event-stream"},
                                                     stream=httpx.ByteStream(chunk() + b"data: [DONE]\n\n"))]
        self.assertEqual("".join(piece.content for piece in self.model.stream("stream")), "yes")
        self.assertEqual([row[-1] for row in self.sink.finished], ["failed", "succeeded"])

    async def test_async_stream_reads_error_and_closes_before_fallback(self):
        self.replies = [httpx.Response(429, headers={"content-type": "application/json"},
                                       stream=httpx.ByteStream(rejection().content)),
                        httpx.Response(200, headers={"content-type": "text/event-stream"},
                                       stream=httpx.ByteStream(chunk() + b"data: [DONE]\n\n"))]
        pieces = [piece.content async for piece in self.model.astream("stream")]
        self.assertEqual("".join(pieces), "yes")
        self.assertEqual([row[-1] for row in self.sink.finished], ["failed", "succeeded"])

    async def test_partial_stream_failure_cannot_replay(self):
        self.replies = [httpx.Response(200, headers={"content-type": "text/event-stream"},
                                       stream=BrokenStream()), complete()]
        parts = []
        with self.assertRaises(httpx.ReadError):
            async for piece in self.model.astream("test"):
                parts.append(piece.content)
        self.assertEqual("".join(parts), "yes")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(breaker_for("one").snapshot()["failures"], 1)

    async def test_connect_timeout_can_fallback(self):
        self.replies = [httpx.ConnectTimeout("not connected"), complete()]
        self.assertEqual((await self.model.ainvoke("hello")).content, "ok")
        self.assertEqual([row[-1] for row in self.sink.finished], ["timed_out", "succeeded"])

    async def test_real_tool_runs_once_and_post_tool_rejection_stays_pinned(self):
        writes = []

        def record(value: str) -> str:
            """将本次测试的确认动作写入内存。"""
            writes.append(value)
            return "ok"

        tool_call = httpx.Response(200, json={
            "id": "test", "model": "large", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None, "tool_calls": [{
                    "type": "function", "id": "effect-1",
                    "function": {"name": "record", "arguments": json.dumps({"value": "confirm"})},
                }],
            }}],
        })
        self.replies = [rejection(), tool_call, rejection(503), complete()]
        agent = create_agent(model=self.model, tools=[record])
        with self.assertRaises(Exception) as exc:
            await agent.ainvoke({"messages": [HumanMessage("do it")]})
        self.assertEqual(classify_model_error(exc.exception)[0], "MODEL_UNAVAILABLE")
        self.assertEqual(writes, ["confirm"])
        self.assertEqual([row[-1] for row in self.sink.started], ["small", "large", "large"])
        final_payload = json.loads(self.calls[-1].content)
        self.assertEqual(final_payload["messages"][-1]["tool_call_id"], "effect-1")

    async def test_no_ambiguous_retry(self):
        for error in (rejection(400), rejection(401), rejection(403), rejection(500),
                      rejection(502), rejection(504), rejection(429, usage={"prompt_tokens": 3}),
                      httpx.Response(503, text="upstream uncertain"),
                      httpx.Response(429, json={"error": {}}, headers={"x-should-retry": "false"}),
                      httpx.ReadTimeout("read"), httpx.WriteTimeout("write"),
                      httpx.ConnectError("certificate could not be verified")):
            with self.subTest(error=type(error)):
                self.switch_run()
                reset_breakers()
                self.calls.clear()
                self.replies = [error, complete()]
                with self.assertRaises(Exception):
                    await self.model.ainvoke("test")
                self.assertEqual(len(self.calls), 1)

    async def test_later_rejection_cannot_replay_after_success(self):
        self.replies = [complete("small"), rejection(), complete()]
        await self.model.ainvoke("original")
        with self.assertRaises(Exception) as exc:
            await self.model.ainvoke("after tool")
        self.assertEqual(classify_model_error(exc.exception)[0], "MODEL_RATE_LIMITED")
        self.assertEqual([row[-1] for row in self.sink.started], ["small", "small"])

    async def test_cancel_and_audit_failure_never_switch(self):
        started = asyncio.Event()

        async def hang(request):
            self.calls.append(request)
            started.set()
            await asyncio.Event().wait()

        transport = self.model.root_async_client._client._transport
        with patch.object(transport, "handle_async_request", side_effect=hang):
            task = asyncio.create_task(self.model.ainvoke("test"))
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.calls), 1)
        self.assertEqual([row[-1] for row in self.sink.finished], ["cancelled"])
        self.switch_run()
        with patch.object(self.sink, "astart", side_effect=ValueError("ledger not available")):
            with self.assertRaises(Exception):
                await self.model.ainvoke("test")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(breaker_for("one").snapshot()["failures"], 0)

    async def test_ledger_connection_timeout_is_not_an_upstream_signal(self):
        for method in ("astart", "afinish"):
            self.switch_run()
            self.calls.clear()
            self.replies = [complete("small"), complete()]
            with self.subTest(method=method), patch.object(
                self.sink, method, side_effect=[httpx.ConnectTimeout("db unavailable"), uuid.uuid4()]
            ):
                with self.assertRaises(Exception):
                    await self.model.ainvoke("test")
                self.assertEqual(len(self.calls), 0 if method == "astart" else 1)
                self.assertEqual(breaker_for("one").snapshot()["failures"], 0)

    async def test_expired_sync_memory_cannot_start_a_backup(self):
        started, release = Event(), Event()

        def late(request):
            self.calls.append(request)
            started.set()
            release.wait(4)
            return rejection()

        transport = self.model.root_client._client._transport
        with patch.object(transport, "handle_request", side_effect=late):
            task = asyncio.create_task(asyncio.to_thread(self.model.invoke, "memory"))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                self.route.revoke()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.sink.started), 1)

    async def test_only_one_fallback_and_dual_open_fail_fast(self):
        for _ in range(3):
            self.switch_run()
            self.replies = [rejection(), rejection(503)]
            with self.assertRaises(Exception):
                await self.model.ainvoke("test")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual([r["state"] for r in route_health()], ["open", "open"])
        self.switch_run()
        with self.assertRaises(RouteUnavailable) as exc:
            await self.model.ainvoke("test")
        self.assertEqual(classify_model_error(exc.exception)[0], "MODEL_ROUTE_UNAVAILABLE")
        self.assertEqual(len(self.sink.started), 6)

    def test_first_open_bypassed_only_if_compatible(self):
        for _ in range(3):
            breaker_for("one").acquire().finish("failure")
        self.replies = [complete()]
        self.assertEqual(self.model.invoke("test").content, "ok")
        self.assertEqual(self.calls[0].url.host, "two.invalid")
        self.switch_run()
        with self.assertRaises(RouteUnavailable):
            self.model.invoke("test", store=True)
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.model._compatible([HumanMessage("a")], None,
                                               {"tools": [{"type": "web_search"}]}))

    def test_no_auto_switch_for_non_chat_and_mismatched_identity(self):
        active_metered_run.set(MeteredRun(uuid.uuid4(), uuid.uuid4()))
        self.replies = [rejection(), complete()]
        with self.assertRaises(Exception):
            self.model.invoke("plan")
        active_metered_run.set(MeteredRun(uuid.uuid4(), uuid.uuid4(), routing=RunRoute("two", lambda: None)))
        with self.assertRaises(RouteUnavailable):
            self.model.invoke("wrong profile")
        self.assertEqual(len(self.calls), 1)

    def test_concurrent_entry_blocks_late_switch(self):
        self.route.begin("one")
        self.route.begin("one")
        self.assertFalse(self.route.switch("two"))

    def test_request_options_cannot_override_key_or_model(self):
        for params in ({"model": "fake"}, {"extra_headers": {"Authorization": "fake"}},
                       {"extra_body": {"model": "fake"}}):
            with self.assertRaises((RouteUnavailable, TypeError)):
                self.model.invoke("test", **params)
        self.assertEqual(len(self.calls), 0)
