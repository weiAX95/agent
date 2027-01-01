"""Offline regression tests for checkpoint routing and request context.

The production agent module initializes remote dependencies when imported. These
tests load only ``chat`` from it and supply a recording agent instead.
"""

import ast
import asyncio
import contextlib
import copy
import datetime
import io
import json
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy.engine import make_url
from chat_graph_loader import attach_chat_workflow


ROOT = Path(__file__).resolve().parents[1]


def load_function(path, name, namespace, *, strip_decorators=True):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    function = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == name
    )
    function = copy.deepcopy(function)
    if strip_decorators:
        function.decorator_list = []
    future_annotations = ast.ImportFrom(
        module="__future__", names=[ast.alias(name="annotations")], level=0
    )
    module = ast.fix_missing_locations(
        ast.Module(body=[future_annotations, function], type_ignores=[])
    )
    exec(compile(module, str(path), "exec"), namespace)
    return namespace[name]


class RecordingAgent:
    def __init__(self):
        self.calls = []

    def invoke(self, payload, **kwargs):
        self.calls.append((payload, kwargs))
        return {"messages": [SimpleNamespace(content="回答")]}


class CheckpointIdentityTests(unittest.TestCase):
    def test_thread_id_is_deterministic_and_isolates_users_and_sessions(self):
        from src.agent.checkpoint import make_thread_id

        self.assertEqual(make_thread_id("alice", "s1"), make_thread_id("alice", "s1"))
        self.assertNotEqual(make_thread_id("alice", "s1"), make_thread_id("bob", "s1"))
        self.assertNotEqual(make_thread_id("alice", "s1"), make_thread_id("alice", "s2"))
        # A plain ``user_id + ':' + session_id`` would collide for this pair.
        self.assertNotEqual(make_thread_id("a:b", "c"), make_thread_id("a", "b:c"))

    def test_checkpoint_lock_key_is_stable_scoped_and_signed_bigint(self):
        from src.agent.checkpoint import checkpoint_lock_id

        lock_id = checkpoint_lock_id("alice", "s1")
        self.assertEqual(lock_id, checkpoint_lock_id("alice", "s1"))
        self.assertNotEqual(lock_id, checkpoint_lock_id("bob", "s1"))
        self.assertNotEqual(lock_id, checkpoint_lock_id("alice", "s2"))
        self.assertNotEqual(checkpoint_lock_id("a:b", "c"), checkpoint_lock_id("a", "b:c"))
        self.assertGreaterEqual(lock_id, -(2**63))
        self.assertLess(lock_id, 2**63)

    def test_checkpoint_dsn_preserves_connection_fields_and_encoded_password(self):
        from src.agent.checkpoint import checkpoint_dsn

        database_url = (
            "postgresql+asyncpg://agent:p%40ss%3Aword@db.example:5432/memory"
            "?sslmode=require&application_name=agent"
        )
        original = make_url(database_url)
        converted = make_url(checkpoint_dsn(database_url))

        self.assertTrue(converted.drivername.startswith("postgresql"))
        self.assertNotIn("asyncpg", converted.drivername)
        for field in ("username", "password", "host", "port", "database", "query"):
            with self.subTest(field=field):
                self.assertEqual(getattr(converted, field), getattr(original, field))

    def test_checkpoint_dsn_rejects_other_database_backends(self):
        from src.agent.checkpoint import checkpoint_dsn

        with self.assertRaises(ValueError):
            checkpoint_dsn("sqlite:///local.db")


class ChatCheckpointTests(unittest.TestCase):
    def setUp(self):
        from src.agent.checkpoint import make_thread_id

        self.agent = RecordingAgent()
        self.namespace = {
            "datetime": datetime,
            "make_thread_id": make_thread_id,
            "route_memory_keys": lambda message: [],
            "route_memory_keys_with_llm": lambda message: SimpleNamespace(
                should_recall=True, memory_keys=[]
            ),
            "should_recall_memory": lambda message: False,
            "_get_memories_by_keys": lambda **kwargs: [],
            "_recall_memories": lambda **kwargs: [],
            "judge_memory": lambda message: SimpleNamespace(memories=[]),
            "should_extract_memory": lambda message: False,
        }
        load_function(
            ROOT / "src/agent/memory/context.py", "_prepare_chat", self.namespace
        )
        attach_chat_workflow(self.namespace)
        self.chat = load_function(ROOT / "src/agent/main.py", "chat", self.namespace)

    def call_chat(self, user_id, session_id, message="你好"):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.chat(message, session_id, user_id, self.agent)

    def test_agent_receives_only_current_user_message_and_scoped_thread(self):
        from src.agent.checkpoint import make_thread_id

        self.assertEqual(self.call_chat("alice", "s1"), "回答")
        payload, kwargs = self.agent.calls[-1]
        self.assertEqual(payload, {"messages": [{"role": "user", "content": "你好"}]})
        self.assertEqual(
            kwargs["config"]["configurable"]["thread_id"],
            make_thread_id("alice", "s1"),
        )
        self.assertIn("system_prompt", kwargs["context"])
        self.assertIn("alice", kwargs["context"]["system_prompt"])

    def test_each_user_and_session_uses_its_own_checkpoint(self):
        for user_id, session_id in [
            ("alice", "shared"),
            ("bob", "shared"),
            ("alice", "second"),
            ("alice", "shared"),
        ]:
            self.call_chat(user_id, session_id)
        thread_ids = [
            kwargs["config"]["configurable"]["thread_id"]
            for _, kwargs in self.agent.calls
        ]
        self.assertEqual(thread_ids[0], thread_ids[3])
        self.assertEqual(len(set(thread_ids)), 3)

    def test_recalled_memory_stays_in_context_outside_checkpoint_messages(self):
        self.namespace["should_recall_memory"] = lambda message: True
        self.namespace["route_memory_keys"] = lambda message: ["current_job"]
        self.namespace["_get_memories_by_keys"] = lambda **kwargs: [
            {"memory_key": "current_job", "memory": "用户是软件工程师"}
        ]
        self.call_chat("alice", "s1")
        payload, kwargs = self.agent.calls[-1]
        self.assertEqual(len(payload["messages"]), 1)
        self.assertEqual(payload["messages"][0]["role"], "user")
        self.assertIn("用户是软件工程师", kwargs["context"]["system_prompt"])

    def test_debug_reads_the_same_scoped_checkpoint_as_chat(self):
        self.call_chat("alice", "s1")
        expected = self.agent.calls[-1][1]["config"]
        seen = []
        reader = SimpleNamespace(
            get_state=lambda config: (
                seen.append(config),
                SimpleNamespace(values={"messages": []}),
            )[1]
        )
        debug_memory = load_function(
            ROOT / "src/agent/main.py", "debug_memory", self.namespace
        )
        with contextlib.redirect_stdout(io.StringIO()):
            debug_memory("s1", "alice", reader)
        self.assertEqual(seen, [expected])

    def test_real_agent_uses_current_prompt_without_storing_system_messages(self):
        from langchain.agents import create_agent
        from langchain.agents.middleware import dynamic_prompt
        from langchain_core.language_models.fake_chat_models import FakeListChatModel
        from langgraph.checkpoint.memory import InMemorySaver
        from pydantic import PrivateAttr

        class RecordingFakeModel(FakeListChatModel):
            _seen_messages: list = PrivateAttr(default_factory=list)

            def _call(self, messages, *args, **kwargs):
                self._seen_messages.append(copy.deepcopy(messages))
                return super()._call(messages, *args, **kwargs)

        prompt = load_function(
            ROOT / "src/agent/main.py",
            "conversation_prompt",
            {"dynamic_prompt": dynamic_prompt},
            strip_decorators=False,
        )
        model = RecordingFakeModel(responses=["第一轮回复", "第二轮回复"])
        agent = create_agent(
            model=model,
            tools=[],
            checkpointer=InMemorySaver(),
            middleware=[prompt],
        )
        config = {"configurable": {"thread_id": "alice:s1"}}

        first = agent.invoke(
            {"messages": [{"role": "user", "content": "第一轮用户"}]},
            config=config,
            context={"system_prompt": "系统提示-第一轮"},
        )
        self.assertEqual(first["messages"][-1].content, "第一轮回复")
        second = agent.invoke(
            {"messages": [{"role": "user", "content": "第二轮用户"}]},
            config=config,
            context={"system_prompt": "系统提示-第二轮"},
        )
        self.assertEqual(second["messages"][-1].content, "第二轮回复")

        self.assertEqual(len(model._seen_messages), 2)
        self.assertEqual(
            [message.type for message in model._seen_messages[1]],
            ["system", "human", "ai", "human"],
        )
        self.assertEqual(
            [message.content for message in model._seen_messages[1]],
            ["系统提示-第二轮", "第一轮用户", "第一轮回复", "第二轮用户"],
        )
        self.assertEqual(
            [message.type for message in agent.get_state(config).values["messages"]],
            ["human", "ai", "human", "ai"],
        )


class ApiThreadpoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_chat_endpoint_streams_and_commits_after_agent_completion(self):
        import uuid
        from api.chat_storage import begin_turn
        from api.chat_stream import persisted_chat_response
        from api.models import ChatLog, ChatMessage
        from src.agent.physical_transport import active_metered_run
        from test_chat_storage import ChatStorageTests

        await ChatStorageTests.asyncSetUp(self)
        try:
            turn = await begin_turn(self.db, self.owner, self.session.id, uuid.uuid4(), "你好")
            # The real request dependency attaches the selected profile before chat_api.
            turn.model_profile = 'default'
            calls = []
            agent = object()

            async def model(**kwargs):
                self.assertEqual(active_metered_run.get().run_id, turn.run_id)
                self.assertEqual(active_metered_run.get().owner_id, self.owner)
                calls.append(kwargs)
                await kwargs["on_token"]("一段")
                return "done", "完整回答"

            namespace = {
                "Depends": lambda *args, **kwargs: None,
                "get_chat_turn": lambda: None,
                "persisted_chat_response": persisted_chat_response,
                "chat_stream": model,
                "_usage_payload": lambda callback: {"available": False},
            }
            endpoint = load_function(ROOT / "api/server.py", "chat_api", namespace)
            http_request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(agent=agent)))
            response = await endpoint(SimpleNamespace(), http_request, turn)
            frames = []
            async for frame in response.body_iterator:
                frames.append(frame)
                if frame.startswith("event: done"):
                    async with self.factory() as reader:
                        self.assertIsNotNone(await reader.get(ChatLog, turn.assistant_id))
                        row = await reader.get(ChatMessage, turn.assistant_id)
                        self.assertEqual(row.status, "completed")
            body = "".join(frames)
            self.assertIn(f'event: token\nid: {turn.assistant_id}:1\ndata: {{"content": "一段"}}', body)
            self.assertIn('event: usage', body)
            done = next(frame for frame in frames if frame.startswith("event: done"))
            payload = json.loads(done.split("data: ", 1)[1])
            self.assertEqual(payload["answer"], "完整回答")
            self.assertEqual(payload["chat_log_id"], str(turn.assistant_id))
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["user_id"], str(self.owner))
            self.assertEqual(calls[0]["session_id"], str(self.session.id))
            self.assertIs(calls[0]["agent"], agent)
            self.assertIsNone(active_metered_run.get())
        finally:
            await ChatStorageTests.asyncTearDown(self)


class TokenUsagePayloadTests(unittest.TestCase):
    def test_aggregates_reported_usage_and_marks_missing_usage(self):
        payload_builder = load_function(
            ROOT / "api/server.py", "_usage_payload", {}
        )
        callback = SimpleNamespace(
            usage_metadata={
                "model-a": {
                    "input_tokens": 11,
                    "output_tokens": 7,
                    "total_tokens": 18,
                    "input_token_details": {"cache_read": 5},
                },
                "model-b": {
                    "input_tokens": 2,
                    "output_tokens": 3,
                    "total_tokens": 5,
                },
            }
        )
        self.assertEqual(
            payload_builder(callback),
            {
                "available": True,
                "models": {
                    "model-a": {
                        "input_tokens": 11,
                        "output_tokens": 7,
                        "total_tokens": 18,
                    },
                    "model-b": {
                        "input_tokens": 2,
                        "output_tokens": 3,
                        "total_tokens": 5,
                    },
                },
                "input_tokens": 13,
                "output_tokens": 10,
                "total_tokens": 23,
            },
        )
        self.assertFalse(
            payload_builder(SimpleNamespace(usage_metadata={}))["available"]
        )


class LifespanTests(unittest.IsolatedAsyncioTestCase):
    def build_fixture(self, *, setup_fails=False, lock_pool_open_fails=False,
                      missing_run_schema=False, missing_usage_schema=False,
                      missing_budget_schema=False, missing_admission_schema=False,
                      missing_nonchat_schema=False, missing_tool_schema=False, missing_stream_schema=False,
                      missing_plan_confirmation_schema=False,
                      missing_task_progress_schema=False,
                      missing_plan_review_schema=False,
                      gateway_enabled=False):
        from src.agent.checkpoint import CHECKPOINT_SETUP_LOCK_ID

        events = []
        configured = {}
        agent = object()
        row_factory = object()

        class FakeConnection:
            async def execute(self, statement, params=None):
                events.append(("setup_lock", statement, params))

            async def run_sync(self, callback, **kwargs):
                events.append(("create_tables", callback, kwargs))

            async def scalar(self, statement):
                events.append(("check_run_schema", statement))
                if missing_stream_schema and "chat_stream_events" in str(statement):
                    return False
                if missing_tool_schema and "tool_audit_events" in str(statement):
                    return False
                if missing_usage_schema and "gateway_model_calls" in statement:
                    return False
                if missing_budget_schema and "gateway_budget_accounts" in statement:
                    return False
                if missing_admission_schema and "gateway_run_admissions" in statement:
                    return False
                if missing_nonchat_schema and "run_kind" in statement:
                    return False
                if missing_plan_confirmation_schema and "plan_draft_confirmations" in statement:
                    return False
                if missing_task_progress_schema and "task_progress_entries" in statement:
                    return False
                if missing_plan_review_schema and "plan_review_confirmations" in statement:
                    return False
                return None if missing_run_schema else "agent_runs"

        class FakeEngine:
            def begin(self):
                class BeginContext:
                    async def __aenter__(self):
                        events.append("engine_begin")
                        return FakeConnection()

                    async def __aexit__(self, exc_type, exc, tb):
                        events.append("engine_end")

                return BeginContext()

            async def dispose(self):
                events.append("engine_dispose")

        class FakePool:
            def __init__(self, **kwargs):
                configured.update(kwargs)
                events.append("pool_create")
                self.is_lock_pool = events.count("pool_create") == 2

            async def open(self, *, wait):
                self.wait = wait
                events.append("pool_open")
                if self.is_lock_pool and lock_pool_open_fails:
                    raise RuntimeError("lock pool failed")

            async def close(self):
                events.append("pool_close")

        class FakeSaver:
            def __init__(self, pool):
                self.pool = pool
                events.append("saver_create")

            async def setup(self):
                events.append("saver_setup")
                if setup_fails:
                    raise RuntimeError("setup failed")

        def fake_build_agent(checkpointer):
            self.assertIsInstance(checkpointer, FakeSaver)
            self.assertIn("saver_setup", events)
            events.append("build_agent")
            return agent

        namespace = {
            "engine": FakeEngine(),
            "Base": SimpleNamespace(metadata=SimpleNamespace(
                create_all=object(),
                sorted_tables=[SimpleNamespace(name="chat_messages"),
                               SimpleNamespace(name="agent_runs"),
                               SimpleNamespace(name="gateway_run_admissions")],
            )),
            "AsyncConnectionPool": FakePool,
            "AsyncPostgresSaver": FakeSaver,
            "build_agent": fake_build_agent,
            "close_agent_resources": lambda: None,
            "available_profiles": lambda: [{'id':'default'}],
            "default_profile_name": lambda: 'default',
            "settings": SimpleNamespace(
                database_url="postgresql+asyncpg://u:p@h/db",
                jwt_verifying_key="test-verifying-key",
                jwt_issuer="test-issuer",
                jwt_audience="test-audience",
                gateway_admission_enabled=gateway_enabled,
                gateway_rpm_limit=5,
                gateway_concurrent_limit=2,
                gateway_budget_currency="USD",
                gateway_reservation_amount=Decimal("3"),
                gateway_redis_url="redis://local-test",
            ),
            "GatewayAdmissionPolicy": lambda *_args: object(),
            "checkpoint_dsn": lambda url: "postgresql://u:p@h/db",
            "CHECKPOINT_SETUP_LOCK_ID": CHECKPOINT_SETUP_LOCK_ID,
            "dict_row": row_factory,
            "text": lambda statement: statement,
        }
        lifespan = load_function(ROOT / "api/server.py", "lifespan", namespace)
        app = SimpleNamespace(state=SimpleNamespace())
        return contextlib.asynccontextmanager(lifespan)(app), app, events, configured, agent, row_factory

    async def test_startup_sets_up_checkpoint_before_building_agent_and_closes_resources(self):
        from src.agent.checkpoint import CHECKPOINT_SETUP_LOCK_ID

        manager, app, events, configured, agent, row_factory = self.build_fixture()
        async with manager:
            self.assertIs(app.state.agent, agent)
            self.assertEqual(events.count("saver_setup"), 1)
            self.assertNotIn("pool_close", events)
            self.assertEqual(events.count("pool_create"), 2)

        self.assertEqual(configured["conninfo"], "postgresql://u:p@h/db")
        event_names = [item[0] if isinstance(item, tuple) else item for item in events]
        setup_lock = next(item for item in events if isinstance(item, tuple) and item[0] == "setup_lock")
        self.assertIn("pg_advisory_xact_lock", setup_lock[1])
        self.assertEqual(
            setup_lock[2],
            {"lock_id": CHECKPOINT_SETUP_LOCK_ID},
        )
        self.assertLess(event_names.index("engine_begin"), event_names.index("setup_lock"))
        self.assertLess(event_names.index("setup_lock"), event_names.index("create_tables"))
        create_tables = next(item for item in events if isinstance(item, tuple) and item[0] == "create_tables")
        self.assertEqual([table.name for table in create_tables[2]["tables"]], ["chat_messages"])
        self.assertLess(event_names.index("create_tables"), event_names.index("check_run_schema"))
        self.assertLess(event_names.index("create_tables"), event_names.index("pool_open"))
        self.assertLess(event_names.index("saver_setup"), event_names.index("engine_end"))
        self.assertLess(event_names.index("engine_end"), event_names.index("build_agent"))
        self.assertFalse(configured["open"])
        self.assertTrue(configured["kwargs"]["autocommit"])
        self.assertIs(configured["kwargs"]["row_factory"], row_factory)
        self.assertEqual(configured["kwargs"]["prepare_threshold"], 0)
        self.assertLess(events.index("pool_open"), events.index("saver_setup"))
        self.assertLess(events.index("saver_setup"), events.index("build_agent"))
        self.assertLess(events.index("build_agent"), events.index("pool_close"))
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_run_migration_prevents_startup(self):
        manager, app, events, *_ = self.build_fixture(missing_run_schema=True)
        with self.assertRaisesRegex(RuntimeError, "20261117_agent_runs.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_nonchat_run_migration_prevents_startup(self):
        manager, _app, events, *_ = self.build_fixture(missing_nonchat_schema=True)
        with self.assertRaisesRegex(RuntimeError, "20261204_gateway_nonchat_runs.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_plan_confirmation_migration_prevents_startup(self):
        manager, _app, events, *_ = self.build_fixture(
            missing_plan_confirmation_schema=True,
        )
        with self.assertRaisesRegex(RuntimeError, "20261204_plan_draft_confirmations.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_task_progress_migration_prevents_startup(self):
        manager, _app, events, *_ = self.build_fixture(
            missing_task_progress_schema=True,
        )
        with self.assertRaisesRegex(RuntimeError, "20261205_task_progress_entries.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_plan_review_migration_prevents_startup(self):
        manager, _app, events, *_ = self.build_fixture(
            missing_plan_review_schema=True,
        )
        with self.assertRaisesRegex(RuntimeError, "20261206_plan_review_confirmations.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_missing_usage_migration_prevents_startup(self):
        manager, app, events, *_ = self.build_fixture(missing_usage_schema=True)
        with self.assertRaisesRegex(RuntimeError, "M3 gateway_usage"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_tool_security_migration_required_before_serving(self):
        manager, _app, events, *_ = self.build_fixture(missing_tool_schema=True)
        with self.assertRaisesRegex(RuntimeError, "20261226_gateway_tool_safety.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_stream_migration_required_before_serving(self):
        manager, _app, events, *_ = self.build_fixture(missing_stream_schema=True)
        with self.assertRaisesRegex(RuntimeError, "20261231_gateway_stream_events.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_enabled_gateway_requires_budget_migration(self):
        manager, _app, events, *_ = self.build_fixture(
            gateway_enabled=True, missing_budget_schema=True,
        )
        with self.assertRaisesRegex(RuntimeError, "20261124_gateway_budget_reservations.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_only_enabled_gateway_requires_admission_migration(self):
        manager, _app, events, *_ = self.build_fixture(
            gateway_enabled=True, missing_admission_schema=True,
        )
        with self.assertRaisesRegex(RuntimeError, "20261224_gateway_run_admissions.sql"):
            async with manager:
                pass
        self.assertNotIn("pool_create", events)
        self.assertEqual(events[-1], "engine_dispose")

        manager, app, *_ = self.build_fixture(missing_admission_schema=True)
        async with manager:
            self.assertIsNone(app.state.gateway_admission)

    async def test_lock_pool_open_failure_closes_both_pools(self):
        manager, app, events, *_ = self.build_fixture(lock_pool_open_fails=True)
        with self.assertRaisesRegex(RuntimeError, "lock pool failed"):
            async with manager:
                pass
        self.assertNotIn("build_agent", events)
        self.assertEqual(events.count("pool_close"), 2)
        self.assertEqual(events[-1], "engine_dispose")

    async def test_failed_checkpoint_setup_still_closes_pool_and_engine(self):
        manager, app, events, *_ = self.build_fixture(setup_fails=True)
        with self.assertRaisesRegex(RuntimeError, "setup failed"):
            async with manager:
                pass
        self.assertNotIn("build_agent", events)
        event_names = [item[0] if isinstance(item, tuple) else item for item in events]
        self.assertLess(event_names.index("setup_lock"), event_names.index("saver_setup"))
        self.assertLess(event_names.index("saver_setup"), event_names.index("engine_end"))
        self.assertIn("pool_close", events)
        self.assertEqual(events[-1], "engine_dispose")


if __name__ == "__main__":
    unittest.main()
