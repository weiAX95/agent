"""A malformed draft gets one repair attempt; transport failures never do."""

import asyncio
import copy
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from langchain_core.exceptions import OutputParserException

from api.plan_drafts import PlanDraft, PlanDraftRequest
from src.agent.plan_draft import generate_plan_draft
from src.agent.plan_draft_control import PlanDraftExecution, active_plan_draft_execution
from src.agent.run_policy import RunLimitError


VALID_DRAFT = {
    "title": "Git 分支与冲突练习计划",
    "summary": "在一次性仓库中练习分支、同一文件的合并冲突和保留记录的撤销操作。",
    "topics": [{
        "title": "制造并核对合并冲突",
        "tasks": [{
            "title": "让两个分支修改同一文件同一行",
            "deliverable": "含共同基线和两项不同修改的练习仓库",
            "done_criteria": "合并第二个分支时 git status 显示 unmerged paths，解决后提交成功",
        }],
    }],
}


def reply(draft):
    return SimpleNamespace(content=json.dumps(draft, ensure_ascii=False))


def missing_task_fields():
    draft = copy.deepcopy(VALID_DRAFT)
    draft["topics"][0]["tasks"][0] = {"title": "让两个分支修改同一文件同一行"}
    return draft


class PlanDraftGenerationTests(unittest.TestCase):
    def setUp(self):
        self.request = PlanDraftRequest(
            goal="在一次性仓库中练习 Git 分支、合并冲突和撤销错误提交。",
            weeks=2, hours_per_week=3,
            background="只用过 git add 和 git commit，只操作虚构文本。",
        )

    def test_valid_draft_uses_one_model_call(self):
        llm = Mock()
        llm.invoke.return_value = reply(VALID_DRAFT)
        with patch("src.agent.plan_draft.get_llm", return_value=llm):
            result = generate_plan_draft(self.request)
        self.assertIsInstance(result, PlanDraft)
        self.assertEqual(result.model_dump(mode="json"), VALID_DRAFT)
        llm.invoke.assert_called_once()

    def test_missing_task_fields_are_repaired_once_with_original_constraints_and_schema(self):
        llm = Mock()
        llm.invoke.side_effect = [reply(missing_task_fields()), reply(VALID_DRAFT)]
        with patch("src.agent.plan_draft.get_llm", return_value=llm):
            result = generate_plan_draft(self.request)
        self.assertEqual(result.model_dump(mode="json"), VALID_DRAFT)
        self.assertEqual(llm.invoke.call_count, 2)
        correction = str(llm.invoke.call_args_list[1].args[0])
        for original in (self.request.goal, self.request.background,
                         f"{self.request.weeks} 周", f"{self.request.hours_per_week} 小时"):
            self.assertIn(original, correction)
        for schema_part in ("JSON Schema", "PlanTask", "required", "topics", "deliverable", "done_criteria"):
            self.assertIn(schema_part, correction)

    def test_two_invalid_drafts_raise_without_defaults_or_a_third_call(self):
        llm = Mock()
        llm.invoke.side_effect = [reply(missing_task_fields()), reply(missing_task_fields()), reply(VALID_DRAFT)]
        with patch("src.agent.plan_draft.get_llm", return_value=llm):
            with self.assertRaises(OutputParserException):
                generate_plan_draft(self.request)
        self.assertEqual(llm.invoke.call_count, 2)

    def test_first_call_timeout_is_propagated_without_retry(self):
        timeout = TimeoutError("first call timed out")
        llm = Mock()
        llm.invoke.side_effect = [timeout, reply(VALID_DRAFT)]
        with patch("src.agent.plan_draft.get_llm", return_value=llm):
            with self.assertRaises(TimeoutError) as caught:
                generate_plan_draft(self.request)
        self.assertIs(caught.exception, timeout)
        llm.invoke.assert_called_once()

    def test_repair_timeout_is_propagated_without_a_third_call_or_partial_draft(self):
        timeout = TimeoutError("repair call timed out")
        llm = Mock()
        llm.invoke.side_effect = [reply(missing_task_fields()), timeout, reply(VALID_DRAFT)]
        with patch("src.agent.plan_draft.get_llm", return_value=llm):
            with self.assertRaises(TimeoutError) as caught:
                generate_plan_draft(self.request)
        self.assertIs(caught.exception, timeout)
        self.assertEqual(llm.invoke.call_count, 2)

    def test_cancelled_execution_does_not_start_a_repair_after_invalid_response(self):
        execution = PlanDraftExecution(deadline=time.monotonic() + 60)

        def invalid_response(_prompt):
            execution.cancelled.set()
            return reply(missing_task_fields())

        llm = Mock()
        llm.invoke.side_effect = invalid_response
        token = active_plan_draft_execution.set(execution)
        try:
            with patch("src.agent.plan_draft.get_llm", return_value=llm):
                with self.assertRaises(asyncio.CancelledError):
                    generate_plan_draft(self.request)
        finally:
            active_plan_draft_execution.reset(token)
        llm.invoke.assert_called_once()

    def test_expired_execution_does_not_start_a_repair_after_invalid_response(self):
        execution = PlanDraftExecution(deadline=time.monotonic() + 60)

        def invalid_response(_prompt):
            execution.deadline = time.monotonic() - 1
            return reply(missing_task_fields())

        llm = Mock()
        llm.invoke.side_effect = invalid_response
        token = active_plan_draft_execution.set(execution)
        try:
            with patch("src.agent.plan_draft.get_llm", return_value=llm):
                with self.assertRaises(RunLimitError) as caught:
                    generate_plan_draft(self.request)
        finally:
            active_plan_draft_execution.reset(token)
        self.assertEqual(caught.exception.code, "RUN_DEADLINE_EXCEEDED")
        llm.invoke.assert_called_once()


if __name__ == "__main__":
    unittest.main()
