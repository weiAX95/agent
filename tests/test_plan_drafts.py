"""Plan draft API contract without a live model or database."""

import unittest
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from api.auth import get_current_user
from api.plan_drafts import PlanDraft, PlanTask, PlanTopic
from api.routers.plan_drafts import router


class PlanDraftApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": "test-user"}
        self.valid_request = {"goal": "学会 FastAPI", "weeks": 4, "hours_per_week": 6}

    async def request(self, payload):
        async with AsyncClient(
            transport=ASGITransport(app=self.app), base_url="http://test"
        ) as client:
            return await client.post("/api/plan-drafts", json=payload)

    async def test_missing_constraints_ask_questions_without_calling_model(self):
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            response = await self.request({"goal": "学会 FastAPI"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "needs_clarification")
        self.assertEqual(len(response.json()["questions"]), 2)
        self.assertIsNone(response.json()["draft"])
        generate.assert_not_called()

    async def test_complete_constraints_return_valid_unsaved_draft(self):
        draft = PlanDraft(
            title="FastAPI 学习计划",
            summary="四周完成接口开发与验证。",
            topics=[PlanTopic(
                title="接口基础",
                tasks=[PlanTask(
                    title="实现接口",
                    deliverable="可运行的 API",
                    done_criteria="启动后返回 200",
                )],
            )],
        )
        with patch("api.routers.plan_drafts.generate_plan_draft", return_value=draft) as generate:
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "draft")
        self.assertEqual(response.json()["draft"]["topics"][0]["tasks"][0]["title"], "实现接口")
        generate.assert_called_once()

    async def test_invalid_constraints_and_missing_auth_do_not_call_model(self):
        with patch("api.routers.plan_drafts.generate_plan_draft") as generate:
            invalid = await self.request({**self.valid_request, "weeks": 0})
            self.app.dependency_overrides.clear()
            unauthorized = await self.request(self.valid_request)
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(unauthorized.status_code, 401)
        generate.assert_not_called()

    async def test_model_failure_has_stable_error_response(self):
        with patch("api.routers.plan_drafts.generate_plan_draft", side_effect=RuntimeError("model down")):
            response = await self.request(self.valid_request)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["detail"], "计划草稿生成失败，请稍后重试")


if __name__ == "__main__":
    unittest.main()
