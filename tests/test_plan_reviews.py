"""T6 复盘事实：仅读取当前用户的真实任务状态。"""

import json
import unittest
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.auth import get_current_user
from api.db import get_db
from api.models import AgentRun, LearningPath, PlanReviewConfirmation, Task, TaskProgressEntry, Topic
from api.routers.plan_reviews import router
from api.routers.tasks import router as task_router
from api.review_drafts import ReviewProposal, context_digest
from src.agent.task_tool import read_plan_review
from src.agent.physical_transport import active_metered_run


class PlanReviewContextTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        self.path_id = uuid.uuid4()
        self.first_id = uuid.uuid4()
        self.second_id = uuid.uuid4()
        self.topic_id = uuid.uuid4()
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            await conn.exec_driver_sql("CREATE TABLE users (id CHAR(32) PRIMARY KEY)")
            await conn.exec_driver_sql("INSERT INTO users (id) VALUES (?), (?)",
                                       (uuid.UUID(self.owner).hex, uuid.UUID(self.other).hex))
            for name in ("chat_sessions", "chat_messages"):
                await conn.exec_driver_sql(f"CREATE TABLE {name} (id CHAR(32) PRIMARY KEY)")
            for table in (LearningPath.__table__, Topic.__table__, Task.__table__,
                          TaskProgressEntry.__table__, PlanReviewConfirmation.__table__,
                          AgentRun.__table__):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            path = LearningPath(id=self.path_id, owner_id=self.owner,
                                title="学习 FastAPI", expected_weeks=4)
            topic = Topic(id=self.topic_id, title="接口", order_index=0)
            topic.tasks.extend([
                Task(id=self.first_id, title="实现接口", status="done", order_index=0,
                     completed_at=datetime(2026, 12, 5, tzinfo=UTC),
                     deliverable="接口文件"),
                Task(id=self.second_id, title="编写测试", status="todo", order_index=1),
            ])
            path.topics.append(topic)
            db.add(path)
            await db.commit()
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.include_router(task_router)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.owner}

        async def session_override():
            async with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = session_override

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def get(self, path_id=None):
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            return await client.get(f"/api/paths/{path_id or self.path_id}/review-context")

    async def confirm(self, body):
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            return await client.post(
                f"/api/paths/{self.path_id}/review-drafts/confirm", json=body,
            )

    async def confirmation_body(self):
        context = (await self.get()).json()["data"]
        return {"confirmation_id": str(uuid.uuid4()), "draft": {
            "path_id": str(self.path_id), "base_digest": context_digest(context),
            "feedback": "请将接口验收增加自动化测试。",
            "summary": "根据进展记录，补充现有任务的验收内容。",
            "changes": [{
                "task_id": str(self.first_id), "field": "title",
                "before": "实现接口", "after": "实现并测试接口",
                "reason": "用户希望测试也属于接口任务的验收范围。",
            }],
        }}

    async def test_snapshot_reports_saved_progress_without_inventing_results(self):
        response = await self.get()
        self.assertEqual(response.status_code, 200)
        context = response.json()["data"]
        self.assertEqual(context["counts"], {"todo": 1, "in_progress": 0, "done": 1})
        tasks = context["topics"][0]["tasks"]
        self.assertEqual([task["title"] for task in tasks], ["实现接口", "编写测试"])
        self.assertEqual(tasks[0]["status"], "done")
        self.assertIsNotNone(tasks[0]["completed_at"])
        self.assertIsNone(tasks[0]["result_summary"])
        self.assertIn("未经核验", context["evidence_note"])
        async with self.sessions() as db:
            self.assertEqual((await db.get(Task, uuid.UUID(tasks[0]["id"]))).status, "done")

    async def test_missing_and_other_users_plan_are_not_returned(self):
        self.assertEqual((await self.get(uuid.uuid4())).status_code, 404)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.other}
        self.assertEqual((await self.get()).status_code, 403)

    async def test_result_record_is_idempotent_and_visible_in_review(self):
        record_id = str(uuid.uuid4())
        body = {"record_id": record_id, "kind": "result", "summary": "接口已部署并返回 200"}
        path = f"/api/tasks/{self.first_id}/records"
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            created = await client.post(path, json=body)
            replay = await client.post(path, json=body)
            conflict = await client.post(path, json={**body, "summary": "另一份成果"})
            listed = await client.get(path)
        self.assertEqual(created.status_code, 201)
        self.assertFalse(created.json()["data"]["replayed"])
        self.assertEqual(replay.status_code, 200)
        self.assertTrue(replay.json()["data"]["replayed"])
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(listed.json()["data"]["items"]), 1)
        context = (await self.get()).json()["data"]
        self.assertEqual(context["topics"][0]["tasks"][0]["result_summary"], body["summary"])
        async with self.sessions() as db:
            self.assertIsNotNone(await db.get(TaskProgressEntry, uuid.UUID(record_id)))

    async def test_other_user_cannot_create_or_list_records(self):
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.other}
        path = f"/api/tasks/{self.first_id}/records"
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            created = await client.post(path, json={
                "record_id": str(uuid.uuid4()), "kind": "progress", "summary": "越权记录",
            })
            listed = await client.get(path)
        self.assertEqual(created.status_code, 403)
        self.assertEqual(listed.status_code, 403)

    async def test_review_uses_latest_record_of_each_kind_for_its_owner(self):
        start = datetime(2026, 12, 5, tzinfo=UTC)
        async with self.sessions() as db:
            db.add_all([
                TaskProgressEntry(id=uuid.uuid4(), task_id=self.first_id,
                                  owner_id=self.owner, kind="progress",
                                  summary="开始联调", created_at=start),
                TaskProgressEntry(id=uuid.uuid4(), task_id=self.first_id,
                                  owner_id=self.owner, kind="progress",
                                  summary="完成联调", created_at=start + timedelta(minutes=2)),
                TaskProgressEntry(id=uuid.uuid4(), task_id=self.first_id,
                                  owner_id=self.owner, kind="result",
                                  summary="接口返回 200", created_at=start + timedelta(minutes=1)),
                TaskProgressEntry(id=uuid.uuid4(), task_id=self.first_id,
                                  owner_id=self.other, kind="result",
                                  summary="不属于此用户", created_at=start + timedelta(minutes=3)),
            ])
            await db.commit()
        task = (await self.get()).json()["data"]["topics"][0]["tasks"][0]
        self.assertEqual(task["progress_summary"], "完成联调")
        self.assertEqual(task["result_summary"], "接口返回 200")

    async def test_chat_review_tool_uses_runtime_owner_and_requests_plan_selection(self):
        async def call(owner, path_id=None):
            with patch("src.agent.task_tool.AsyncSessionLocal", self.sessions):
                raw = await read_plan_review.coroutine(
                    path_id=path_id,
                    runtime=SimpleNamespace(context={"user_id": owner}),
                )
            return json.loads(raw)

        self.assertEqual((await call(self.owner))["data"]["path_id"], str(self.path_id))
        self.assertEqual((await call(self.other))["status"], "no_plan")
        self.assertEqual((await call(self.other, str(self.path_id)))["status"], "not_found")
        self.assertEqual((await call(self.owner, "invalid"))["status"], "invalid_plan")
        async with self.sessions() as db:
            db.add(LearningPath(id=uuid.uuid4(), owner_id=self.owner, title="第二个计划"))
            await db.commit()
        multiple = await call(self.owner)
        self.assertEqual(multiple["status"], "needs_selection")
        self.assertEqual(len(multiple["plans"]), 2)
        self.assertEqual((await call(self.owner, str(self.path_id)))["status"], "ok")

    async def test_review_draft_previews_validated_changes_without_writing_plan(self):
        proposal = ReviewProposal.model_validate({
            "summary": "根据用户反馈，补充现有任务的验收范围。",
            "changes": [{
                "task_id": str(self.first_id), "field": "title",
                "before": "实现接口", "after": "实现并测试接口",
                "reason": "用户希望同时覆盖测试与接口实现。",
            }],
        })

        async def metered(_db, _owner, input_data, generator, *_args):
            return generator(input_data), uuid.uuid4()

        with patch("api.routers.plan_reviews.generate_metered_plan_draft", metered), \
             patch("api.routers.plan_reviews.generate_review_proposal", return_value=proposal):
            async with AsyncClient(transport=ASGITransport(app=self.app),
                                   base_url="http://test") as client:
                response = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "请把接口任务的测试也加入验收范围。"},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["status"], "draft")
        draft = response.json()["data"]["draft"]
        self.assertEqual(draft["changes"][0]["after"], "实现并测试接口")
        self.assertEqual(len(draft["base_digest"]), 64)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Task, self.first_id)).title, "实现接口")

        stale = proposal.model_copy(deep=True)
        stale.changes[0].before = "不存在的原值"
        with patch("api.routers.plan_reviews.generate_metered_plan_draft", metered), \
             patch("api.routers.plan_reviews.generate_review_proposal", return_value=stale):
            async with AsyncClient(transport=ASGITransport(app=self.app),
                                   base_url="http://test") as client:
                rejected = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "请把接口任务的测试也加入验收范围。"},
                )
        self.assertEqual(rejected.status_code, 502)

    async def test_review_draft_asks_for_details_when_no_change_is_supported(self):
        proposal = ReviewProposal(summary="目前缺少延期原因，请说明新的可投入时间。", changes=[])

        async def metered(_db, _owner, input_data, generator, *_args):
            return generator(input_data), uuid.uuid4()

        with patch("api.routers.plan_reviews.generate_metered_plan_draft", metered), \
             patch("api.routers.plan_reviews.generate_review_proposal", return_value=proposal):
            async with AsyncClient(transport=ASGITransport(app=self.app),
                                   base_url="http://test") as client:
                response = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "最近进度变慢，需要调整一下。"},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["status"], "needs_clarification")
        self.assertNotIn("draft", response.json()["data"])

    async def test_due_date_preview_and_confirmation_preserve_progress_and_results(self):
        record_id = uuid.uuid4()
        async with self.sessions() as db:
            task = await db.get(Task, self.second_id)
            task.status = "in_progress"
            task.due_date = date(2026, 12, 12)
            db.add(TaskProgressEntry(
                id=record_id, task_id=self.second_id, owner_id=self.owner,
                kind="result", summary="已完成两个接口用例，其余仍待补充。",
                created_at=datetime(2026, 12, 9, 8, tzinfo=UTC),
            ))
            await db.commit()
        before = (await self.get()).json()["data"]
        proposal = ReviewProposal.model_validate({
            "summary": "根据本周可投入时间，将测试任务截止日期延后一周。",
            "changes": [{
                "task_id": str(self.second_id), "field": "due_date",
                "before": "2026-12-12", "after": "2026-12-19",
                "reason": "已有两个用例，本周时间不足，需要延后剩余验证。",
            }],
        })

        async def metered(_db, _owner, input_data, generator, *_args):
            return generator(input_data), uuid.uuid4()

        with patch("api.routers.plan_reviews.generate_metered_plan_draft", metered), \
             patch("api.routers.plan_reviews.generate_review_proposal", return_value=proposal):
            async with AsyncClient(transport=ASGITransport(app=self.app),
                                   base_url="http://test") as client:
                preview = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "本周只有两小时，请将测试截止日期从 2026-12-12 延至 2026-12-19。"},
                )
        self.assertEqual(preview.status_code, 200)
        self.assertEqual(preview.json()["data"]["status"], "draft")
        draft = preview.json()["data"]["draft"]
        self.assertEqual(draft["changes"], proposal.model_dump(mode="json")["changes"])
        self.assertEqual(draft["base_digest"], context_digest(before))
        self.assertEqual((await self.get()).json()["data"], before)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 0)

        body = {"confirmation_id": str(uuid.uuid4()), "draft": draft}
        confirmed = await self.confirm(body)
        replay = await self.confirm(body)
        self.assertEqual((confirmed.status_code, replay.status_code), (201, 200))
        self.assertFalse(confirmed.json()["data"]["replayed"])
        self.assertTrue(replay.json()["data"]["replayed"])
        self.assertEqual(replay.json()["data"]["review"], confirmed.json()["data"]["review"])
        expected = json.loads(json.dumps(before))
        expected["topics"][0]["tasks"][1]["due_date"] = "2026-12-19"
        self.assertEqual((await self.get()).json()["data"], expected)
        self.assertEqual(confirmed.json()["data"]["review"]["plan"], expected)
        async with self.sessions() as db:
            task = await db.get(Task, self.second_id)
            self.assertEqual(task.due_date, date(2026, 12, 19))
            self.assertEqual(task.status, "in_progress")
            self.assertIsNone(task.completed_at)
            self.assertIsNotNone((await db.get(Task, self.first_id)).completed_at)
            record = await db.get(TaskProgressEntry, record_id)
            self.assertEqual((record.task_id, record.owner_id, record.kind, record.summary),
                             (self.second_id, self.owner, "result", "已完成两个接口用例，其余仍待补充。"))
            self.assertEqual(await db.scalar(select(func.count()).select_from(TaskProgressEntry)), 1)
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 1)

    async def test_invalid_or_nonstandard_due_dates_never_write_tasks_or_receipts(self):
        async with self.sessions() as db:
            task = await db.get(Task, self.second_id)
            task.due_date = date(2026, 12, 12)
            await db.commit()
        before = (await self.get()).json()["data"]

        async def metered(_db, _owner, input_data, generator, *_args):
            return generator(input_data), uuid.uuid4()

        for invalid_date in ("2026-02-30", "2026-2-3", "20261219", "2026-12-19T00:00:00"):
            with self.subTest(due_date=invalid_date):
                proposal = ReviewProposal.model_validate({
                    "summary": "仅调整测试任务截止日期，保留现有进度记录。",
                    "changes": [{
                        "task_id": str(self.second_id), "field": "due_date",
                        "before": "2026-12-12", "after": invalid_date,
                        "reason": "根据用户反馈调整测试任务的截止日期。",
                    }],
                })
                with patch("api.routers.plan_reviews.generate_metered_plan_draft", metered), \
                     patch("api.routers.plan_reviews.generate_review_proposal", return_value=proposal):
                    async with AsyncClient(transport=ASGITransport(app=self.app),
                                           base_url="http://test") as client:
                        preview = await client.post(
                            f"/api/paths/{self.path_id}/review-drafts",
                            json={"feedback": "本周时间不足，请调整测试任务截止日期。"},
                        )
                self.assertEqual(preview.status_code, 502)
                # 直接提交草稿也必须重新校验，不能依赖预览接口曾验证过。
                rejected = await self.confirm({
                    "confirmation_id": str(uuid.uuid4()), "draft": {
                        "path_id": str(self.path_id), "base_digest": context_digest(before),
                        "feedback": "本周时间不足，请调整测试任务截止日期。",
                        **proposal.model_dump(mode="json"),
                    },
                })
                self.assertEqual(rejected.status_code, 409)
                self.assertEqual((await self.get()).json()["data"], before)
                async with self.sessions() as db:
                    self.assertEqual((await db.get(Task, self.second_id)).due_date, date(2026, 12, 12))
                    self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 0)

    async def test_review_draft_requires_feedback_and_owner_before_model(self):
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            self.assertEqual((await client.post(
                f"/api/paths/{self.path_id}/review-drafts", json={"feedback": "短"},
            )).status_code, 422)
            self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.other}
            with patch("api.routers.plan_reviews.generate_review_proposal") as model:
                forbidden = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "请调整这一项任务的验收范围。"},
                )
            self.assertEqual(forbidden.status_code, 403)
            model.assert_not_called()

    async def test_review_headers_identify_real_runs_for_draft_clarification_and_failure(self):
        observed = []
        proposal = ReviewProposal.model_validate({
            "summary": "根据实际进展，补充测试任务的完成标准。",
            "changes": [{
                "task_id": str(self.second_id), "field": "title",
                "before": "编写测试", "after": "编写接口集成测试",
                "reason": "用户希望验证实际接口请求的行为。",
            }],
        })

        def generate(_request):
            observed.append(active_metered_run.get().run_id)
            return proposal

        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            with patch("api.routers.plan_reviews.generate_review_proposal", side_effect=generate):
                draft = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "请把测试任务明确为接口集成测试。"},
                )
            self.assertEqual(draft.status_code, 200)
            self.assertEqual(draft.headers["X-Run-ID"], str(observed[-1]))
            proposal = ReviewProposal(summary="请补充延期原因以及下一周能投入的小时数。", changes=[])
            with patch("api.routers.plan_reviews.generate_review_proposal", side_effect=generate):
                clarification = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "进度变慢了，请帮我复盘一下。"},
                )
            self.assertEqual(clarification.json()["data"]["status"], "needs_clarification")
            self.assertEqual(clarification.headers["X-Run-ID"], str(observed[-1]))
            # 使用契约有效但业务无变化的模型建议触发生成后的服务端校验错误。
            proposal = ReviewProposal.model_validate({
                "summary": "请核对测试任务是否需要调整以及具体调整范围。",
                "changes": [{
                    "task_id": str(self.second_id), "field": "title", "before": "编写测试",
                    "after": "编写测试", "reason": "这项建议没有任何实际变化。",
                }],
            })
            with patch("api.routers.plan_reviews.generate_review_proposal", side_effect=generate):
                failed = await client.post(
                    f"/api/paths/{self.path_id}/review-drafts",
                    json={"feedback": "请检查测试任务是否需要调整。"},
                )
            self.assertEqual(failed.status_code, 502)
            self.assertEqual(failed.headers["X-Run-ID"], str(observed[-1]))
            invalid = await client.post(
                f"/api/paths/{self.path_id}/review-drafts", json={"feedback": "短"},
            )
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn("X-Run-ID", invalid.headers)
        async with self.sessions() as db:
            runs = (await db.scalars(select(AgentRun).order_by(AgentRun.created_at, AgentRun.id))).all()
            self.assertEqual(len(runs), 3)
            self.assertEqual({run.id for run in runs}, set(observed))
            self.assertEqual(sorted(run.status for run in runs), ["failed", "succeeded", "succeeded"])

    async def test_confirmation_is_atomic_replayable_and_queryable(self):
        body = await self.confirmation_body()
        first = await self.confirm(body)
        async with self.sessions() as db:
            later = await db.get(Task, self.second_id)
            later.title = "后续单独编辑"
            await db.commit()
        replay = await self.confirm(body)
        changed = {**body, "draft": {**body["draft"], "summary": "另一份修改后的任务调整总结。"}}
        conflict = await self.confirm(changed)
        stale = await self.confirm({**body, "confirmation_id": str(uuid.uuid4())})
        self.assertEqual((first.status_code, replay.status_code,
                          conflict.status_code, stale.status_code), (201, 200, 409, 409))
        saved = first.json()["data"]["review"]
        self.assertFalse(first.json()["data"]["replayed"])
        self.assertTrue(replay.json()["data"]["replayed"])
        self.assertEqual(replay.json()["data"]["review"], saved)
        self.assertEqual(saved["plan"]["topics"][0]["tasks"][0]["title"], "实现并测试接口")
        self.assertEqual(saved["plan"]["topics"][0]["tasks"][1]["title"], "编写测试")
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            lookup = await client.get(
                f"/api/paths/{self.path_id}/review-drafts/confirmations/{body['confirmation_id']}",
            )
        self.assertEqual(lookup.json()["data"]["review"], saved)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 1)

    async def test_stale_or_other_users_draft_cannot_modify_plan(self):
        body = await self.confirmation_body()
        async with self.sessions() as db:
            task = await db.get(Task, self.first_id)
            task.status = "in_progress"
            await db.commit()
        stale = await self.confirm(body)
        self.assertEqual(stale.status_code, 409)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Task, self.first_id)).title, "实现接口")
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 0)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": self.other}
        denied = await self.confirm(body)
        self.assertEqual(denied.status_code, 403)
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            hidden = await client.get(
                f"/api/paths/{self.path_id}/review-drafts/confirmations/{body['confirmation_id']}",
            )
        self.assertEqual(hidden.status_code, 404)

    async def test_new_task_invalidates_review_baseline(self):
        body = await self.confirmation_body()
        async with AsyncClient(transport=ASGITransport(app=self.app),
                               base_url="http://test") as client:
            created = await client.post("/api/tasks", json={
                "topic_id": str(self.topic_id), "title": "补充文档",
            })
        self.assertEqual(created.status_code, 200)
        self.assertEqual((await self.confirm(body)).status_code, 409)

    async def test_failed_second_write_rolls_back_first_change_and_receipt(self):
        body = await self.confirmation_body()
        body["draft"]["changes"].append({
            "task_id": str(self.second_id), "field": "title",
            "before": "编写测试", "after": "编写集成测试",
            "reason": "用户需要验证接口的真实请求流程。",
        })

        def fail_second(_mapper, _connection, target):
            if target.id == self.second_id:
                raise RuntimeError("simulated second write failure")

        event.listen(Task, "before_update", fail_second)
        try:
            failed = await self.confirm(body)
        finally:
            event.remove(Task, "before_update", fail_second)
        self.assertEqual(failed.status_code, 503)
        async with self.sessions() as db:
            self.assertEqual((await db.get(Task, self.first_id)).title, "实现接口")
            self.assertEqual((await db.get(Task, self.second_id)).title, "编写测试")
            self.assertEqual(await db.scalar(select(func.count()).select_from(PlanReviewConfirmation)), 0)


if __name__ == "__main__":
    unittest.main()
