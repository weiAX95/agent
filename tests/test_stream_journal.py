"""离线串联真实聊天路由、独立读取会话、增量重放与输出保护。"""

import asyncio
import json
import os
import unittest
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
from sqlalchemy import delete, func, select, update

from api.models import AgentRun, ChatLog, ChatMessage, ChatRunEvent, ChatSession, ChatStreamEvent, User
from chat_api_fixture import MemoryLockPool, make_app
import test_chat_storage as fixtures


def parse(response):
    events = []
    for frame in response.text.strip().split("\n\n"):
        if not frame.startswith("event: "):
            continue
        fields = dict(line.split(": ", 1) for line in frame.splitlines())
        events.append((fields["event"], fields.get("id"), json.loads(fields["data"])))
    return events


class JournalTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = fixtures.ChatStorageTests.asyncTearDown

    async def asyncSetUp(self):
        await fixtures.ChatStorageTests.asyncSetUp(self)
        self.runs = 0
        self.pool = MemoryLockPool()
        self.session_id = self.session.id
        self.data = {"request_id": str(uuid.uuid4()), "session_id": str(self.session_id),
                     "message": "测试断线重连"}
        self.enterContext(patch.dict(os.environ, {
            "GATEWAY_GUARDRAIL_DENY_JSON": "[]", "GATEWAY_GUARDRAIL_MODE": "stream",
            "GATEWAY_EXACT_CACHE_TTL_SECONDS": "0",
        }))

        async def model(**kw):
            self.runs += 1
            return await self.respond(**kw)

        self.app = make_app(self.factory, self.pool, model)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ))

    async def respond(self, **kw):
        await kw["on_token"]("第一段")
        await kw["on_activity"]("research", "started")
        await kw["on_token"]("第二段")
        return "done", "第一段第二段"

    async def post(self, cursor=None, owner=None, **changes):
        headers = {"x-test-user": str(owner or self.owner)}
        if cursor is not None:
            headers["Last-Event-ID"] = cursor
        return await self.client.post("/api/chat", headers=headers, json={**self.data, **changes})

    async def count(self, cls):
        async with self.factory() as db:
            return await db.scalar(select(func.count()).select_from(cls))

    async def test_each_committed_position_and_concurrent_terminal_replay(self):
        response = await self.post()
        self.assertEqual(response.status_code, 200)
        initial = response.headers["X-Chat-Stream-ID"]
        first = parse(response)
        names = [e[0] for e in first]
        self.assertEqual(names, ["token", "agent_step", "token", "agent_step", "agent_step", "usage", "done"])
        mid = first[-1][2]["message_id"]
        self.assertEqual(initial, mid + ":0")
        self.assertEqual([e[1] for e in first], [f"{mid}:{seq}" for seq in range(1, len(first)+1)])
        attempts = await asyncio.gather(*(self.post(f"{mid}:{seq}") for seq in range(len(first)+1)))
        for seq, result in enumerate(attempts):
            with self.subTest(cursor=seq):
                self.assertEqual(result.status_code, 204 if seq == len(first) else 200)
                events = parse(result)
                self.assertEqual([e[:2] for e in events], [e[:2] for e in first[seq:]])
                if events:
                    self.assertEqual(events[:-1], first[seq:-1])
                    self.assertEqual(events[-1][2], {**first[-1][2], "replayed": True})
        ordinary = parse(await self.post())
        self.assertEqual([entry[0] for entry in ordinary], ["done"])
        self.assertEqual(self.runs, 1)
        self.assertEqual(await self.count(ChatLog), 1)
        self.assertEqual(await self.count(AgentRun), 1)
        self.assertEqual(await self.count(ChatStreamEvent), len(first))

    async def test_readers_can_follow_running_request_without_taking_execution_lock(self):
        seen, release = asyncio.Event(), asyncio.Event()

        async def slow(**kw):
            await kw["on_token"]("第一段")
            seen.set()
            await release.wait()
            await kw["on_token"]("第二段")
            return "done", "第一段第二段"

        self.respond = slow
        original = asyncio.create_task(self.post())
        await asyncio.wait_for(seen.wait(), 3)
        try:
            async with self.factory() as db:
                mid = await db.scalar(select(ChatStreamEvent.message_id).where(ChatStreamEvent.sequence == 1))
            self.assertIsNotNone(mid)
            with patch("api.stream_journal.asyncio.sleep", wraps=asyncio.sleep) as waiting:
                readers = [asyncio.create_task(self.post(f"{mid}:1")) for _ in range(2)]
                for _ in range(100):
                    await asyncio.wait([*readers], timeout=.01)
                    if waiting.call_count >= 2:
                        break
                self.assertGreaterEqual(waiting.call_count, 2)
                self.assertEqual(self.pool.borrowed, 1)
                self.assertTrue(all(not t.done() for t in readers))
        finally:
            release.set()
        result, left, right = await asyncio.wait_for(asyncio.gather(original, *readers), 5)
        self.assertEqual(parse(left), parse(right))
        self.assertEqual(parse(left)[:-1], parse(result)[1:-1])
        self.assertEqual(parse(left)[-1][0], "done")
        self.assertEqual((self.runs, self.pool.borrowed), (1, 0))

    async def test_invalid_unknown_or_mismatched_cursor_is_strictly_read_only(self):
        response = await self.post()
        cursor = response.headers["X-Chat-Stream-ID"]
        prefix = cursor[:-1]
        for invalid in ("", "1", prefix + "-1", prefix + "01", prefix + "1234567890", "bad:1"):
            self.assertEqual((await self.post(invalid)).status_code, 400)
        self.assertEqual((await self.post(prefix + "9999")).status_code, 409)
        self.assertEqual((await self.post(f"{uuid.uuid4()}:1")).status_code, 404)
        self.assertEqual((await self.post(cursor, owner=self.other)).status_code, 404)
        self.assertEqual((await self.post(cursor, request_id=str(uuid.uuid4()))).status_code, 404)
        self.assertEqual((await self.post(cursor, message="不同内容")).status_code, 409)
        self.assertEqual((await self.post(cursor, model_profile="other")).status_code, 409)
        self.assertEqual((await self.client.post("/api/chat", json=self.data,
                                               headers={"Last-Event-ID": cursor})).status_code, 401)
        duplicate = await self.client.post("/api/chat", json=self.data, headers=[
            ("x-test-user", str(self.owner)), ("Last-Event-ID", cursor), ("last-event-id", cursor)])
        self.assertEqual(duplicate.status_code, 400)
        self.assertEqual((self.runs, await self.count(AgentRun)), (1, 1))

    async def test_permission_or_policy_changes_and_disabled_user_revoke_cursor(self):
        cursor = (await self.post()).headers["X-Chat-Stream-ID"]
        for key, value in (("GATEWAY_TOOL_PERMISSIONS_JSON", "{}"),
                           ("GATEWAY_GUARDRAIL_DENY_JSON", '["第二段"]'),
                           ("GATEWAY_WEB_ALLOWED_HOSTS", "internal.example")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                result = await self.post(cursor)
                self.assertEqual(result.status_code, 409)
                self.assertNotIn("第一段", result.text)
        await self.db.execute(update(User).where(User.id == self.owner).values(is_active=False))
        await self.db.commit()
        self.assertEqual((await self.post(cursor)).status_code, 404)
        self.assertEqual((await self.post()).status_code, 404)
        self.assertEqual(self.runs, 1)

    async def test_expiration_gaps_and_deleted_session_fail_closed(self):
        cursor = (await self.post()).headers["X-Chat-Stream-ID"]
        await self.db.execute(delete(ChatStreamEvent).where(ChatStreamEvent.sequence == 2))
        await self.db.commit()
        self.assertEqual((await self.post(cursor)).status_code, 410)
        await self.db.execute(update(ChatStreamEvent).values(created_at=datetime.now(UTC)-timedelta(days=2)))
        await self.db.commit()
        self.assertEqual((await self.post(cursor[:-1] + "3")).status_code, 410)
        await self.db.execute(update(ChatSession).values(deleted_at=datetime.now(UTC)))
        await self.db.commit()
        self.assertEqual((await self.post(cursor)).status_code, 404)
        self.assertEqual(self.runs, 1)

    async def test_retention_preview_and_apply_keep_messages_and_only_prune_expired_logs(self):
        from tools.prune_chat_streams import prune

        cursor = (await self.post()).headers["X-Chat-Stream-ID"]
        await self.db.execute(update(ChatStreamEvent).values(created_at=datetime.now(UTC)-timedelta(days=2)))
        await self.db.commit()
        fresh_id = str(uuid.uuid4())
        fresh = (await self.post(request_id=fresh_id)).headers["X-Chat-Stream-ID"]
        previous = await self.count(ChatStreamEvent)
        async with self.factory.begin() as db:
            self.assertEqual(await prune(db), {"mode": "preview", "message_count": 1})
        self.assertEqual(await self.count(ChatStreamEvent), previous)
        async with self.factory.begin() as db:
            self.assertEqual(await prune(db, apply=True), {"mode": "apply", "message_count": 1})
        async with self.factory.begin() as db:
            self.assertEqual((await prune(db, apply=True))["message_count"], 0)
        self.assertEqual((await self.post(cursor)).status_code, 410)
        self.assertEqual((await self.post(fresh, request_id=fresh_id)).status_code, 200)
        self.assertEqual(await self.count(ChatStreamEvent), previous // 2)
        self.assertEqual(await self.count(ChatMessage), 4)
        self.assertEqual(await self.count(ChatLog), 2)
        self.assertEqual(await self.count(AgentRun), 2)
        self.assertEqual(parse(await self.post())[-1][0], "done")
        self.assertEqual(self.runs, 2)

    async def test_pruning_keeps_an_expired_stream_until_it_is_finalized(self):
        from api.chat_storage import begin_turn
        from tools.prune_chat_streams import prune

        turn = await begin_turn(self.db, self.owner, self.session_id, uuid.uuid4(),
                                "生成中", stream_scope="test")
        await turn.start_run()
        await self.db.execute(update(ChatStreamEvent).values(
            created_at=datetime.now(UTC) - timedelta(days=2)))
        await self.db.commit()
        async with self.factory.begin() as db:
            self.assertEqual((await prune(db, apply=True))["message_count"], 0)
            self.assertIsNotNone(await db.get(ChatStreamEvent, (turn.assistant_id, 0)))
        await turn.finish("stopped", "")
        async with self.factory.begin() as db:
            self.assertEqual((await prune(db, apply=True))["message_count"], 1)
        self.assertEqual(await self.count(ChatStreamEvent), 0)
        self.assertEqual(await self.count(ChatMessage), 2)

    async def test_input_blocked_before_title_messages_run_or_charge(self):
        secret = "sk-" + "Q" * 25
        with self.assertLogs("api.stream_journal", "WARNING") as logs:
            result = await self.post(message="我的密钥是 " + secret)
        self.assertEqual(result.status_code, 422)
        self.assertEqual(result.json()["detail"]["code"], "CHAT_INPUT_BLOCKED")
        self.assertNotIn(secret, str(logs.output) + result.text)
        self.assertEqual((self.runs, self.pool.borrowed), (0, 0))
        for cls in (AgentRun, ChatMessage, ChatLog, ChatStreamEvent):
            self.assertEqual(await self.count(cls), 0)
        await self.db.refresh(self.session)
        self.assertEqual(self.session.title, "新会话")

    async def test_split_secret_and_unsafe_metadata_never_reach_output_or_history(self):
        secret = "sk-" + "T" * 23
        for where in ("token", "answer", "progress", "research"):
            with self.subTest(where=where):
                async def unsafe(**kw):
                    await kw["on_token"]("原本安全的文字")
                    if where == "token":
                        await kw["on_token"](secret[:12])
                        await kw["on_token"](secret[12:])
                    elif where == "progress":
                        await kw["on_activity"]("progress", "started", {"summary": secret})
                    elif where == "research":
                        await kw["on_activity"]("research", "completed", {"sources": [{"title": secret}]})
                    return "done", secret

                self.respond = unsafe
                self.data["request_id"] = str(uuid.uuid4())
                with self.assertLogs("api.chat_stream", "WARNING") as logs:
                    result = await self.post()
                cursor = result.headers["X-Chat-Stream-ID"]
                for response in (result, await self.post(), await self.post(cursor)):
                    self.assertEqual(parse(response)[-1][2]["code"], "CHAT_OUTPUT_BLOCKED")
                    self.assertNotIn(secret[:12], response.text)
                self.assertNotIn(secret[:12], str(logs.output))
        self.assertEqual(self.runs, 4)
        self.assertEqual(await self.count(ChatLog), 0)
        async with self.factory() as db:
            rows = (await db.scalars(select(ChatMessage).where(ChatMessage.role == "assistant"))).all()
            self.assertTrue(all(row.content == "" and row.status == "failed" for row in rows))
            for cls, field in ((ChatRunEvent, "summary"), (ChatRunEvent, "sources"), (ChatStreamEvent, "payload")):
                for row in (await db.scalars(select(cls))).all():
                    self.assertNotIn(secret[:12], str(getattr(row, field)))

    async def test_buffered_mode_suppresses_all_tokens_on_late_failure(self):
        async def unsafe(**kw):
            await kw["on_token"]("安全开头")
            await kw["on_token"]("内部词")
            return "done", "安全开头内部词"

        self.respond = unsafe
        with patch.dict(os.environ, GATEWAY_GUARDRAIL_MODE="buffer", GATEWAY_GUARDRAIL_DENY_JSON='["内部词"]'):
            result = await self.post()
            self.assertNotIn("安全开头", result.text)
            self.assertNotIn("内部词", result.text)
            self.assertEqual(parse(result)[-1][2]["code"], "CHAT_OUTPUT_BLOCKED")
