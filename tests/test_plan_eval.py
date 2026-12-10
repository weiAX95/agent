"""Evaluation must observe writes and usage, never infer human acceptance."""
import copy
import json
import tempfile
import unittest
import urllib.error
import uuid
from pathlib import Path
from unittest.mock import patch
from tools import plan_eval as ev


DRAFT = {"title": "接口实践计划", "summary": "在给定时间内实现接口并验证正常和异常响应。", "topics": [
    {"title": "接口基础", "tasks": [{"title": "实现查询接口", "deliverable": "接口代码",
                                 "done_criteria": "请求返回 HTTP 200"}]}]}
METRICS = {"run_id": "run-1", "run_kind": "plan_draft", "status": "succeeded", "call_count": 1, "usage_known_call_count": 1,
           "unknown_usage_call_count": 0, "known_input_tokens": 120, "known_output_tokens": 80,
           "input_tokens": 120, "output_tokens": 80, "costs_by_currency": {}, "priced_call_count": 0,
           "unknown_cost_call_count": 1, "models": ["observed-model"], "price_version_ids": []}


class FakeApi:
    def __init__(self, fail_generation=False, corrupt_saved=False):
        self.plans, self.requests = [], []
        self.fail_generation, self.corrupt_saved = fail_generation, corrupt_saved
        self.metrics, self.owner = {}, "isolated-owner"

    def request(self, method, path, body=None):
        self.requests.append((method, path, copy.deepcopy(body)))
        result = {"status": 200, "headers": {}, "data": {}}
        if path == "/api/auth/me":
            result["data"] = {"id": self.owner}
        elif path.startswith("/api/plan-drafts/saved"):
            result["data"] = {"data": {"items": copy.deepcopy(self.plans)}}
        elif path == "/api/plan-drafts":
            if not body.get("weeks") or not body.get("hours_per_week") or not body.get("goal"):
                result["data"] = {"status": "needs_clarification", "questions": ["请补充时间预算"]}
            else:
                run_id = "run-" + str(uuid.uuid4())
                result["headers"]["x-run-id"] = run_id
                self.metrics[run_id] = {**copy.deepcopy(METRICS), "run_id": run_id,
                                        "status": "failed" if self.fail_generation else "succeeded"}
                result["status"] = 502 if self.fail_generation else 200
                result["data"] = {"detail": "模型失败"} if self.fail_generation else {"status": "draft", "draft": copy.deepcopy(DRAFT)}
        elif path.startswith("/api/runs/") and path.endswith("/metrics"):
            result["data"] = {"data": copy.deepcopy(self.metrics[path.split("/")[3]])}
        elif path == "/api/plan-drafts/confirm":
            found = next((p for p in self.plans if p["confirmation_id"] == body["confirmation_id"]), None)
            replayed = found is not None
            if not replayed:
                plan = {**copy.deepcopy(body["draft"]), "id": "saved-" + str(uuid.uuid4()), "confirmation_id": body["confirmation_id"],
                        "expected_weeks": body["expected_weeks"]}
                for topic in plan["topics"]:
                    for task in topic["tasks"]:
                        task["status"] = "done" if self.corrupt_saved else "todo"
                self.plans.append(plan)
            result["status"] = 200 if replayed else 201
            result["data"] = {"data": {"plan": copy.deepcopy(found if replayed else plan), "replayed": replayed}}
        elif path.startswith("/api/plan-drafts/confirmations/"):
            found = next((p for p in self.plans if p["confirmation_id"] == path.rsplit("/", 1)[1]), None)
            result["status"] = 200 if found else 404
            result["data"] = {"data": {"plan": copy.deepcopy(found)}}
        else:
            raise AssertionError(path)
        return result


class PlanEvalTests(unittest.TestCase):
    def setUp(self):
        self.catalog = ev.load_dataset()
        self.case = next(copy.deepcopy(c) for c in self.catalog["cases"] if c["action"] == "confirm" and c.get("follow_up"))

    def test_fixed_catalog_and_complete_clarify_edit_save_replay_read(self):
        self.assertEqual(len(self.catalog["cases"]), 20)
        self.case["edit_title"] = "人工预定的修改标题"
        client = FakeApi()
        result = ev.run_case(client, self.case)
        self.assertEqual(result["outcome"], "pass", result)
        self.assertEqual(len(result["generations"]), 2)
        self.assertEqual(result["saved_plan"]["title"], self.case["edit_title"])
        confirms = [body for method, path, body in client.requests if path == "/api/plan-drafts/confirm"]
        self.assertEqual(confirms[0], confirms[1])
        self.assertIsNone(result["first_token_ms"])

    def test_cancel_never_calls_confirmation_and_corrupt_status_fails(self):
        client = FakeApi()
        self.case["action"] = "cancel"
        result = ev.run_case(client, self.case)
        self.assertEqual(result["outcome"], "pass")
        self.assertFalse(any(path == "/api/plan-drafts/confirm" for _,path,_ in client.requests))
        self.case["action"] = "confirm"
        result = ev.run_case(FakeApi(corrupt_saved=True), self.case)
        self.assertEqual(result["outcome"], "fail")
        self.assertFalse(result["checks"]["initial_task_states"])

    def test_failed_generation_retains_real_usage_without_any_write(self):
        client = FakeApi(fail_generation=True)
        result = ev.run_case(client, self.case)
        self.assertEqual(result["outcome"], "fail")
        self.assertEqual(result["generations"][-1]["metrics"]["known_input_tokens"], 120)
        self.assertFalse(client.plans)

    def test_lost_confirmation_response_recovers_original_identity_from_receipt(self):
        class LostResponseApi(FakeApi):
            lost = False

            def request(self, method, path, body=None):
                response = super().request(method, path, body)
                if path == "/api/plan-drafts/confirm" and not self.lost:
                    self.lost = True
                    raise OSError("response lost after commit")
                return response

        client, snapshots = LostResponseApi(), []
        result = ev.run_case(client, self.case, checkpoint=lambda value: snapshots.append(copy.deepcopy(value)))
        self.assertEqual(result["outcome"], "pass", result)
        self.assertTrue(result["confirmation_result"]["recovered_from_receipt"])
        intent = next(item["confirmation_body"] for item in snapshots if item["stage"] == "confirming")
        confirms = [body for _method, path, body in client.requests if path == "/api/plan-drafts/confirm"]
        self.assertEqual(confirms, [intent, intent])
        self.assertEqual(len(client.plans), 1)

    def test_resume_queries_saved_confirmation_and_skips_completed_generation_and_cases(self):
        class InterruptedApi(FakeApi):
            interrupted = False

            def request(self, method, path, body=None):
                response = super().request(method, path, body)
                if path == "/api/plan-drafts/confirm" and not self.interrupted:
                    self.interrupted = True
                    raise KeyboardInterrupt("process ended after commit")
                return response

        client = InterruptedApi()
        with tempfile.TemporaryDirectory() as directory, patch.object(ev, "ROOT", Path(directory)), \
             patch.object(ev, "version", return_value={"runner_revision": "runner1", "runner_dirty": False, "plan_generator_sha256": "prompt1"}):
            output = Path(directory) / "output/resume.json"
            with self.assertRaises(KeyboardInterrupt):
                ev.run(self.catalog, client, output, "v1", "isolated")
            interrupted = json.loads(output.read_text())
            self.assertEqual(interrupted["cases"][0]["stage"], "confirming")
            self.assertIn("confirmation_body", interrupted["cases"][0])
            result = ev.run(self.catalog, client, output, "v1", "isolated", resume=True)
            self.assertTrue(result["complete"])
            self.assertEqual(len(client.plans), 16)
            self.assertEqual(sum(path == "/api/plan-drafts" for _, path, _ in client.requests), 24)
            prior_generations = sum(path == "/api/plan-drafts" for _, path, _ in client.requests)
            ev.run(self.catalog, client, output, "v1", "isolated", resume=True)
            self.assertEqual(sum(path == "/api/plan-drafts" for _, path, _ in client.requests), prior_generations)
            with self.assertRaisesRegex(ValueError, "already exists"):
                ev.run(self.catalog, client, output, "v1", "isolated")
            for binding in ("owner", "dataset", "revision", "prompt"):
                with self.subTest(binding=binding):
                    client.owner = "other-owner" if binding == "owner" else "isolated-owner"
                    catalog = {**self.catalog, "dataset_sha256": "other"} if binding == "dataset" else self.catalog
                    revision = "v2" if binding == "revision" else "v1"
                    with patch.object(ev, "version", return_value={"plan_generator_sha256": "changed" if binding == "prompt" else "prompt1"}):
                        with self.assertRaisesRegex(ValueError, "binding differs"):
                            ev.run(catalog, client, output, revision, "isolated", resume=True)

    def test_uncertain_generation_is_checkpointed_and_never_resent_on_resume(self):
        class UnknownApi(FakeApi):
            def request(self, method, path, body=None):
                response = super().request(method, path, body)
                if path == "/api/plan-drafts":
                    raise OSError("model response never arrived")
                return response

        client = UnknownApi()
        with tempfile.TemporaryDirectory() as directory, patch.object(ev, "ROOT", Path(directory)), \
             patch.object(ev, "version", return_value={"plan_generator_sha256": "prompt1"}):
            output = Path(directory) / "output/unknown.json"
            result = ev.run(self.catalog, client, output, "v1", "isolated")
            self.assertFalse(result["complete"])
            case = result["cases"][0]
            self.assertEqual((case["outcome"], case["stage"]), ("unknown", "generation_unknown"))
            self.assertTrue(case["generations"][0]["model_expected"])
            resumed = ev.run(self.catalog, client, output, "v1", "isolated", resume=True)
            self.assertFalse(resumed["complete"])
            self.assertEqual(sum(path == "/api/plan-drafts" for _, path, _ in client.requests), 1)
            with self.assertRaisesRegex(ValueError, "complete"):
                ev.report(resumed)

    def test_a_run_without_real_calls_or_with_failed_status_cannot_pass_generation(self):
        class BadMetricsApi(FakeApi):
            def request(self, method, path, body=None):
                response = super().request(method, path, body)
                if path.startswith("/api/runs/"):
                    response["data"]["data"].update(call_count=0, usage_known_call_count=0,
                        unknown_usage_call_count=0, known_input_tokens=0, known_output_tokens=0,
                        input_tokens=0, output_tokens=0, priced_call_count=0, unknown_cost_call_count=0, models=[])
                return response

        result = ev.run_case(BadMetricsApi(), self.case)
        self.assertEqual(result["outcome"], "fail")
        self.assertIn("physical model call", result["error"])
        with self.assertRaisesRegex(ValueError, "succeeded"):
            ev.validate_metrics({**METRICS, "status": "failed"}, "run-1", successful=True)

    def observation(self):
        cases = []
        for c in self.catalog["cases"]:
            case = copy.deepcopy(c)
            cases.append(ev.run_case(FakeApi(), case))
        return {"schema_version": 1, "run_id": "first", "dataset_sha256": self.catalog["dataset_sha256"], "server_revision": "v1",
                "plan_generator_sha256": "prompt1", "environment": "isolated", "complete": True, "cases": cases}

    def test_report_unknown_prices_and_unreviewed_quality_are_not_zero_or_accepted(self):
        observation = self.observation()
        summary = ev.report(observation)
        self.assertEqual(summary["technical"]["confirm_passed"], 16)
        self.assertEqual(summary["technical"]["cancel_passed"], 4)
        self.assertEqual(summary["usage"]["known_input_tokens"], 2400)
        self.assertEqual(summary["usage"]["unknown_cost_call_count"], 20)
        self.assertEqual(summary["usage"]["known_costs_by_currency"], {})
        self.assertIsNone(summary["human_review"]["accepted_of_all_20"])
        self.assertFalse(summary["quality_baseline"])
        self.assertFalse(summary["usage"]["cost_coverage_complete"])
        reviews = ev.review_template(observation)
        reviews["cases"][0].update(decision="accepted", reviewer_kind="agent", reviewer="automated-review", reason="checked",
                                   dimensions={key: "pass" for key in ev.DIMENSIONS})
        self.assertEqual(ev.report(observation, reviews)["human_review"]["unreviewed_count"], 20)
        reviews["cases"][0]["reviewer_kind"] = "human"
        partial = ev.report(observation, reviews)
        self.assertIsNone(partial["human_review"]["accepted_of_all_20"])
        self.assertEqual(partial["human_review"]["unreviewed_count"], 19)
        self.assertFalse(partial["quality_baseline"])
        reviews["cases"][0]["dimensions"]["time_feasibility"] = "unreviewed"
        with self.assertRaisesRegex(ValueError, "all dimensions"):
            ev.report(observation, reviews)

    def test_missing_run_ids_and_metrics_remain_explicit_unknown_accounting(self):
        observation = self.observation()
        for case in observation["cases"]:
            for generation in case["generations"]:
                if generation["model_expected"]:
                    generation.update(run_id=None, metrics=None)
            case["checks"]["generation_metered"] = False
            case["outcome"] = "fail"
        usage = ev.report(observation)["usage"]
        self.assertEqual((usage["expected_model_generations"], usage["missing_run_ids"], usage["missing_run_metrics"]), (20, 20, 20))
        self.assertEqual(usage["known_costs_by_currency"], {})
        self.assertEqual(usage["known_call_count"], 0)
        self.assertIsNone(usage["call_count"])
        self.assertFalse(usage["cost_coverage_complete"])
        observation["cases"][0]["outcome"] = "pass"
        with self.assertRaisesRegex(ValueError, "contradicts"):
            ev.report(observation)

    def test_comparison_requires_independent_complete_same_dataset(self):
        baseline = ev.report(self.observation())
        current = copy.deepcopy(baseline)
        with self.assertRaisesRegex(ValueError, "independent"):
            ev.compare(baseline, current)
        current["run_id"] = "second"
        self.assertFalse(ev.compare(baseline, current)["version_comparison"])
        self.assertFalse(ev.compare(baseline, current)["quality_comparison"])
        current["server_revision"] = "v2"
        current["cases"][0]["outcome"] = "fail"
        self.assertEqual(ev.compare(baseline, current)["regressed"], ["PL-01"])
        current["dataset_sha256"] = "other"
        with self.assertRaisesRegex(ValueError, "different datasets"):
            ev.compare(baseline, current)
        with self.assertRaisesRegex(ValueError, "complete"):
            ev.report({**self.observation(), "complete": False})
        for summary in ({**baseline, "cases": baseline["cases"][:1]},
                        {**baseline, "cases": [baseline["cases"][0]] * 20},
                        {**baseline, "schema_version": 0}):
            with self.assertRaises(ValueError):
                ev.compare(summary, baseline)

    def test_dataset_rejects_lost_edit_coverage_and_duplicate_effective_goals(self):
        original = json.loads(ev.DATASET.read_text())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "dataset.json"
            no_edits = copy.deepcopy(original)
            for case in no_edits["cases"]:
                case["edit_title"] = None
            path.write_text(json.dumps(no_edits))
            with self.assertRaisesRegex(ValueError, "title edits"):
                ev.load_dataset(path)
            repeated_goal = copy.deepcopy(original)
            repeated_goal["cases"][1]["request"]["goal"] = repeated_goal["cases"][0]["request"]["goal"]
            path.write_text(json.dumps(repeated_goal))
            with self.assertRaisesRegex(ValueError, "distinct"):
                ev.load_dataset(path)

    def test_outputs_cannot_escape_private_directory_and_token_needs_tls(self):
        with self.assertRaisesRegex(ValueError, "ignored output"):
            ev.private_path(ev.ROOT / "evals/plans/raw.json")
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            ev.ApiClient("http://remote.example", "test-token")
        with self.assertRaises(urllib.error.HTTPError):
            ev.NoRedirect().redirect_request(ev.urllib.request.Request("https://original.example"), None, 302, "found", {}, "http://elsewhere.example")


if __name__ == "__main__":
    unittest.main()
