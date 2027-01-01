"""Offline behavior checks for the request-scoped chat business graph."""

import asyncio
import json
import unittest
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.errors import GraphRecursionError
from langgraph.graph import START, StateGraph

from src.agent.chat_guardrails import OutputGuard
from src.agent.chat_workflow import ChatServices, build_chat_workflow
from src.agent.run_policy import RunController, RunLimitError, RunLimits
from src.agent.research_agent import build_research_tool


class FakeAgent:
    def __init__(self):
        self.calls = []

    def invoke(self, payload, **kwargs):
        self.calls.append((payload, kwargs))
        return {"messages": [AIMessage(content="回答")]}

    async def astream(self, payload, **kwargs):
        self.calls.append((payload, kwargs))
        yield {
            "type": "messages",
            "data": (AIMessageChunk(content="回"), {"langgraph_node": "model"}),
        }
        yield {
            "type": "messages",
            "data": (AIMessageChunk(content="答"), {"langgraph_node": "model"}),
        }
        yield {
            "type": "updates",
            "data": {"model": {"messages": [AIMessage(content="回答")]}},
        }


def make_services(events, *, write_fails=False):
    def prepare(message, session_id, user_id, agent, callbacks=None):
        events.append("recall")
        return (
            {},
            lambda keys: [],
            {"messages": [{"role": "user", "content": message}]},
            {"configurable": {"thread_id": f"{user_id}:{session_id}"}},
            {"system_prompt": "召回内容"},
        )

    def save(values):
        events.append("persist")
        if write_fails:
            raise RuntimeError("Milvus down")

    async def no_op(*args):
        return None

    return ChatServices(
        prepare_chat=prepare,
        should_extract_memory=lambda message: True,
        judge_memory=lambda message, callbacks=None: SimpleNamespace(
            memories=[SimpleNamespace(memory_key="food_preference", memory="喜欢茶")]
        ),
        resolve_memories=lambda items, message, callbacks=None: None,
        validate_memory_resolutions=lambda batch, existing: {},
        save_to_memory=SimpleNamespace(invoke=save),
        replace_memory=lambda **kwargs: None,
        content_to_text=lambda content: content if isinstance(content, str) else "",
        restore_stopped_turn=no_op,
        discard_incomplete_turn=no_op,
    )


class ChatWorkflowTests(unittest.TestCase):
    def test_sync_graph_runs_recall_answer_and_memory_stages(self):
        events = []
        agent = FakeAgent()
        workflow = build_chat_workflow(make_services(events))
        result = workflow.invoke(
            {"message": "我喜欢茶", "session_id": "s1", "user_id": "alice", "agent": agent}
        )
        self.assertEqual(result["answer"], "回答")
        self.assertEqual(result["memory_status"], "saved")
        self.assertEqual(events, ["recall", "persist"])
        self.assertEqual(agent.calls[0][1]["config"]["configurable"]["thread_id"], "alice:s1")

    def test_memory_failure_after_answer_keeps_answer(self):
        events = []
        workflow = build_chat_workflow(make_services(events, write_fails=True))
        with self.assertLogs("src.agent.chat_workflow", level="ERROR"):
            result = workflow.invoke(
                {"message": "我喜欢茶", "session_id": "s1", "user_id": "alice", "agent": FakeAgent()}
            )
        self.assertEqual(result["answer"], "回答")
        self.assertEqual(result["memory_error"], "persist")
        self.assertEqual(result["memory_status"], "pending")


class ChatStreamWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_research_step_persistence_failure_escapes_tool_error_message(self):
        from typing import TypedDict

        class InnerState(TypedDict):
            messages: list

        worker = StateGraph(InnerState)
        worker.add_node("model", lambda _state: {"messages": [AIMessage(content="资料")]})
        worker.add_edge(START, "model")
        with patch("src.agent.research_agent.create_agent", return_value=worker.compile()):
            research = build_research_tool(object(), [])

        def parent_model(_state):
            return {"messages": [AIMessage(content="", tool_calls=[{
                "id": "research-1", "name": "research", "args": {"query": "资料"},
            }])]}

        async def parent_tools(_state):
            try:
                await research.ainvoke({"query": "资料"})
            except RuntimeError:
                # 模拟 LangGraph ToolNode 将工具错误转为消息，Run 仍必须失败。
                return {"messages": [ToolMessage(content="tool error", tool_call_id="research-1")]}
            self.fail("研究步的数据库失败未传出")

        parent = StateGraph(InnerState)
        parent.add_node("model", parent_model)
        parent.add_node("tools", parent_tools)
        parent.add_edge(START, "model")
        parent.add_edge("model", "tools")
        parent.add_edge("tools", "model")
        controller = RunController(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                                   RunLimits(max_steps=5, timeout_seconds=30))
        controller.start()
        persisted_steps = []

        async def on_step():
            if controller.steps == 2:
                raise RuntimeError("Run 步数 CAS 写入失败")
            persisted_steps.append(controller.record_step())

        async def on_token(_token):
            pass

        with self.assertRaisesRegex(RuntimeError, "CAS 写入失败"):
            await build_chat_workflow(make_services([])).ainvoke({
                "message": "查资料", "session_id": "s1", "user_id": "alice",
                "agent": parent.compile(), "on_token": on_token,
                "run_controller": controller, "on_step": on_step,
            })
        self.assertEqual(persisted_steps, [1, 2])

    async def test_research_subgraph_shares_run_budget_before_tool_effect(self):
        effects = []
        parent_calls = []

        from typing import TypedDict

        class InnerState(TypedDict):
            messages: list

        def research_model(_state):
            return {"messages": [AIMessage(content="检索前", tool_calls=[{
                "id": "search-1", "name": "search_web", "args": {"query": "资料"},
            }])]}

        def search(_state):
            effects.append("external-search")
            return {"messages": []}

        worker_graph = StateGraph(InnerState)
        worker_graph.add_node("model", research_model)
        worker_graph.add_node("tools", search)
        worker_graph.add_edge(START, "model")
        worker_graph.add_edge("model", "tools")
        worker_graph.add_edge("tools", "model")
        with patch("src.agent.research_agent.create_agent", return_value=worker_graph.compile()):
            research = build_research_tool(object(), [])

        def parent_model(_state):
            parent_calls.append("model")
            return {"messages": [AIMessage(content="", tool_calls=[{
                "id": "research-1", "name": "research", "args": {"query": "资料"},
            }])]}

        async def parent_tools(_state):
            result = await research.ainvoke({"query": "资料"})
            return {"messages": [ToolMessage(content=result, tool_call_id="research-1")]}

        parent_graph = StateGraph(InnerState)
        parent_graph.add_node("model", parent_model)
        parent_graph.add_node("tools", parent_tools)
        parent_graph.add_edge(START, "model")
        parent_graph.add_edge("model", "tools")
        parent_graph.add_edge("tools", "model")
        async def on_token(_token):
            pass
        for limit, expected_effects in ((3, []), (4, ["external-search"])):
            with self.subTest(limit=limit):
                effects.clear()
                parent_calls.clear()
                controller = RunController(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                                           RunLimits(max_steps=limit, timeout_seconds=30))
                controller.start()
                persisted_steps = []

                async def on_step():
                    persisted_steps.append(controller.record_step())

                with self.assertRaises(RunLimitError) as raised:
                    await build_chat_workflow(make_services([])).ainvoke({
                        "message": "查资料", "session_id": "s1", "user_id": "alice",
                        "agent": parent_graph.compile(), "on_token": on_token,
                        "run_controller": controller, "on_step": on_step,
                    })
                self.assertEqual(raised.exception.code, "RUN_STEP_LIMIT_EXCEEDED")
                self.assertEqual(persisted_steps, list(range(1, limit + 1)))
                self.assertEqual(effects, expected_effects)
                self.assertEqual(parent_calls, ["model"])

    async def test_real_graph_limit_stops_next_tool_dispatch(self):
        effects = []

        def model(_state):
            return {"messages": [AIMessage(content="继续")]}

        def tools(_state):
            effects.append("tool")
            return {"messages": []}

        from typing import TypedDict

        class InnerState(TypedDict):
            messages: list

        graph = StateGraph(InnerState)
        graph.add_node("model", model)
        graph.add_node("tools", tools)
        graph.add_edge(START, "model")
        graph.add_edge("model", "tools")
        graph.add_edge("tools", "model")
        agent = graph.compile()
        controller = RunController(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                                   RunLimits(max_steps=3, timeout_seconds=30))
        controller.start()

        async def on_token(_token):
            pass

        async def on_step():
            controller.record_step()

        with self.assertRaises(GraphRecursionError):
            await build_chat_workflow(make_services([])).ainvoke({
                "message": "继续", "session_id": "s1", "user_id": "alice",
                "agent": agent, "on_token": on_token,
                "run_controller": controller, "on_step": on_step,
            })
        self.assertEqual(effects, ["tool"])
        self.assertLessEqual(controller.steps, 3)

    async def test_run_limit_reaches_inner_agent_and_counts_updates(self):
        controller = RunController(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(),
                                   RunLimits(max_steps=3, timeout_seconds=30))
        controller.start()
        agent = FakeAgent()
        steps = []

        async def on_token(_token):
            pass

        async def on_step():
            steps.append(controller.record_step())

        await build_chat_workflow(make_services([])).ainvoke({
            "message": "你好", "session_id": "s1", "user_id": "alice",
            "agent": agent, "on_token": on_token,
            "run_controller": controller, "on_step": on_step,
        })
        self.assertEqual(agent.calls[0][1]["config"]["recursion_limit"], 3)
        self.assertEqual(steps, [1])

    async def test_limited_research_reports_incomplete_instead_of_completed(self):
        class LimitedAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(
                    content="", tool_calls=[{"id": "call-1", "name": "research", "args": {"query": "天气"}}]
                )]}}}
                yield {"type": "updates", "data": {"tools": {"messages": [ToolMessage(
                    tool_call_id="call-1",
                    content='{"status":"limited","summary":"无法确认","sources":[]}',
                )]}}}
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(content="无法确认实时天气")]}}}

        activities = []
        async def on_activity(agent, status, details=None):
            activities.append((agent, status, details))
        async def on_token(token):
            pass
        await build_chat_workflow(make_services([])).ainvoke({
            "message": "天气", "session_id": "s1", "user_id": "alice",
            "agent": LimitedAgent(), "on_token": on_token, "on_activity": on_activity,
        })
        self.assertEqual(activities[-1], ("research", "failed", {"sources": [], "reason": "limited"}))

    async def test_model_progress_tool_is_published_before_answer_tokens(self):
        class ProgressAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(
                    content="", tool_calls=[{"id": "progress-1", "name": "report_progress",
                                             "args": {"summary": "先核对问题里的时间范围"}}]
                )]}}}
                yield {"type": "messages", "data": (
                    AIMessageChunk(content="答案"), {"langgraph_node": "model"}
                )}
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(content="答案")]}}}

        observed = []
        async def on_activity(agent, status, details=None):
            observed.append((agent, status, details))
        async def on_token(token):
            observed.append(("token", token))
        result = await build_chat_workflow(make_services([])).ainvoke({
            "message": "复杂问题", "session_id": "s1", "user_id": "alice",
            "agent": ProgressAgent(), "on_token": on_token, "on_activity": on_activity,
        })
        self.assertEqual(observed[:2], [
            ("progress", "started", {"summary": "先核对问题里的时间范围"}),
            ("token", "答案"),
        ])
        self.assertEqual(result["answer"], "答案")

    async def test_research_updates_report_progress_without_streaming_tool_result(self):
        class ResearchAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(
                    content="", tool_calls=[{"id": "call-1", "name": "research", "args": {"query": "资料"}}]
                )]}}}
                yield {"type": "updates", "data": {"tools": {"messages": [ToolMessage(
                    tool_call_id="call-1", content="内部资料，不应直出"
                )]}}}
                yield {"type": "messages", "data": (
                    AIMessageChunk(content="结论"), {"langgraph_node": "model"}
                )}
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(content="结论")]}}}

        activities = []
        tokens = []
        async def on_activity(agent, status, details=None): activities.append((agent, status))
        async def on_token(token): tokens.append(token)
        workflow = build_chat_workflow(make_services([]))
        result = await workflow.ainvoke({
            "message": "查资料", "session_id": "s1", "user_id": "alice",
            "agent": ResearchAgent(), "on_token": on_token, "on_activity": on_activity,
        })
        self.assertEqual(activities, [("research", "started"), ("research", "completed")])
        self.assertEqual(tokens, ["结论"])
        self.assertEqual(result["answer"], "结论")

    async def test_task_tool_updates_pair_results_by_call_id_without_streaming_raw_records(self):
        private_summary = "仅供模型理解的私人成果摘要"
        result_data = {
            "status": "ok", "data": {"counts": {"todo": 1, "in_progress": 0, "done": 1},
                                        "result_summary": private_summary},
        }

        class TaskAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                yield {"type": "updates", "data": {"model": {"messages": [AIMessage(
                    content="", tool_calls=[
                        {"id": "today-1", "name": "read_today_tasks", "args": {}},
                        {"id": "review-2", "name": "read_plan_review", "args": {}},
                    ],
                )]}}}
                # 未配对消息不应发事件；两项工具逆序返回也必须保留正确的工具名称。
                yield {"type": "updates", "data": {"tools": {"messages": [
                    ToolMessage(tool_call_id="unknown-call", content=json.dumps(result_data)),
                    ToolMessage(tool_call_id="review-2", content=json.dumps(result_data)),
                    ToolMessage(tool_call_id="today-1", content='{"status":"no_plan"}'),
                ]}}}
                yield {"type": "messages", "data": (
                    AIMessageChunk(content="有一项已记录完成。"), {"langgraph_node": "model"},
                )}
                yield {"type": "updates", "data": {"model": {"messages": [
                    AIMessage(content="有一项已记录完成。"),
                ]}}}

        activities, tokens = [], []

        async def on_activity(agent, status, details=None):
            activities.append((agent, status, details))

        async def on_token(token):
            tokens.append(token)

        result = await build_chat_workflow(make_services([])).ainvoke({
            "message": "请读取任务并复盘", "session_id": "s1", "user_id": "alice",
            "agent": TaskAgent(), "on_token": on_token, "on_activity": on_activity,
        })
        self.assertEqual(activities, [
            ("read_today_tasks", "started", None), ("read_plan_review", "started", None),
            ("read_plan_review", "completed", result_data),
            ("read_today_tasks", "completed", {"status": "no_plan"}),
        ])
        self.assertEqual(tokens, ["有一项已记录完成。"])
        self.assertEqual(result["answer"], "有一项已记录完成。")
        self.assertNotIn(private_summary, "".join(tokens))

    async def test_task_tool_errors_and_non_result_outcomes_are_classified(self):
        cases = [
            ('{"status":"ok"}', "error", "failed"),
            ("invalid JSON", "success", "failed"),
            ('{"status":"unavailable"}', "success", "failed"),
            ('{"status":"invalid_plan"}', "success", "failed"),
            ('{"status":"no_plan"}', "success", "completed"),
            ('{"status":"needs_selection","plans":[]}', "success", "completed"),
            ('{"status":"not_found"}', "success", "completed"),
        ]
        for content, tool_status, expected_status in cases:
            with self.subTest(content=content, tool_status=tool_status):
                class OutcomeAgent(FakeAgent):
                    async def astream(self, payload, **kwargs):
                        yield {"type": "updates", "data": {"model": {"messages": [AIMessage(
                            content="", tool_calls=[{
                                "id": "review-1", "name": "read_plan_review", "args": {},
                            }],
                        )]}}}
                        yield {"type": "updates", "data": {"tools": {"messages": [ToolMessage(
                            tool_call_id="review-1", content=content, status=tool_status,
                        )]}}}
                        yield {"type": "updates", "data": {"model": {"messages": [
                            AIMessage(content="当前不能给出指定计划的成果。"),
                        ]}}}

                activities = []

                async def on_activity(agent, status, details=None):
                    activities.append((agent, status, details))

                async def on_token(_token):
                    pass

                await build_chat_workflow(make_services([])).ainvoke({
                    "message": "请复盘", "session_id": "s1", "user_id": "alice",
                    "agent": OutcomeAgent(), "on_token": on_token, "on_activity": on_activity,
                })
                self.assertEqual([(agent, status) for agent, status, _details in activities], [
                    ("read_plan_review", "started"), ("read_plan_review", expected_status),
                ])
                if expected_status == "completed":
                    self.assertEqual(activities[-1][2]["status"], json.loads(content)["status"])

    async def test_async_graph_emits_tokens_and_returns_complete_answer(self):
        events = []
        tokens = []
        workflow = build_chat_workflow(make_services(events))

        async def on_token(token):
            tokens.append(token)

        result = await workflow.ainvoke(
            {
                "message": "我喜欢茶",
                "session_id": "s1",
                "user_id": "alice",
                "agent": FakeAgent(),
                "on_token": on_token,
            }
        )
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["answer"], "回答")
        self.assertEqual(tokens, ["回", "答"])
        self.assertEqual(events, ["recall", "persist"])

    async def test_cancelled_stream_restores_stopped_turn_and_skips_memory(self):
        started = asyncio.Event()
        restored = []
        events = []

        class SlowAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                yield {
                    "type": "messages",
                    "data": (AIMessageChunk(content="部分"), {"langgraph_node": "model"}),
                }
                await asyncio.sleep(3600)

        async def on_token(token):
            started.set()

        async def restore(*args):
            restored.append(args)

        services = make_services(events)
        services = ChatServices(
            **{**services.__dict__, "restore_stopped_turn": restore}
        )
        workflow = build_chat_workflow(services)
        task = asyncio.create_task(workflow.ainvoke({
            "message": "问题", "session_id": "s1", "user_id": "alice",
            "agent": SlowAgent(), "on_token": on_token,
        }))
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        result = await asyncio.wait_for(task, timeout=2)
        self.assertEqual((result["status"], result["answer"]), ("stopped", "部分"))
        self.assertEqual(len(restored), 1)
        self.assertEqual(events, ["recall"])

    @patch.dict("os.environ", KNOWLEDGE_VERIFY_CLAIMS="0", GATEWAY_GUARDRAIL_MODE="stream",
                GATEWAY_GUARDRAIL_DENY_JSON='["内部资料"]')
    async def test_cancelled_stream_restores_only_guard_approved_text(self):
        class CancelledAgent(FakeAgent):
            async def astream(self, payload, **kwargs):
                for token in ("已", "公开内", "部"):
                    yield {
                        "type": "messages",
                        "data": (AIMessageChunk(content=token), {"langgraph_node": "model"}),
                    }
                raise asyncio.CancelledError

        guard = OutputGuard()

        async def on_token(token):
            return guard.feed(token)

        restore = AsyncMock()
        services = replace(make_services([]), restore_stopped_turn=restore)
        result = await build_chat_workflow(services).ainvoke({
            "message": "问题", "session_id": "s1", "user_id": "alice",
            "agent": CancelledAgent(), "on_token": on_token,
        })
        self.assertEqual((result["status"], result["answer"]), ("stopped", "已公开"))
        restore.assert_awaited_once()
        self.assertEqual(restore.await_args.args[-1], "已公开")


if __name__ == "__main__":
    unittest.main()
