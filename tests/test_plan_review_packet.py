"""A review packet preserves missing evidence and renders model text as data."""
import json
import tempfile
import unittest
from pathlib import Path

from tools import plan_review_packet as packet


class PlanReviewPacketTests(unittest.TestCase):
    def test_code_quotes_stay_readable_while_html_is_escaped(self):
        rendered = packet.text("{'extension': '.txt'} <script>bad()</script>")
        self.assertIn("'extension'", rendered)
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("&#x27;", rendered)

    def setUp(self):
        self.catalog = packet.load_catalog()
        self.run = {"schema_version": 1, "dataset_sha256": self.catalog["dataset_sha256"],
                    "run_id": "synthetic-test-run", "complete": False, "cases": []}

    def observed_case(self):
        return {"case_id": "PL-01", "action": "confirm", "stage": "done", "outcome": "pass",
                "checks": {"saved_fields_match": True}, "request": self.catalog["cases"][0]["request"],
                "generated_draft": {"title": "观察到的真实标题", "summary": "观察到的摘要", "topics": [{
                    "title": "观察到的主题", "tasks": [{"title": "观察到的任务", "deliverable": "观察到的产出",
                                                         "done_criteria": "观察到的完成标准"}]}]},
                "generations": [{"http_status": 200, "duration_ms": 130, "run_id": "model-run", "metrics": None}],
                "first_token_ms": None, "first_token_reason": "non_streaming"}

    def test_not_run_never_becomes_a_generated_plan_or_accepted_review(self):
        result = packet.render_packet(self.run, self.catalog)
        self.assertIn("未完成：部分题目未运行", result)
        self.assertEqual(result.count("没有此目标的独立观察"), 20)
        self.assertEqual(result.count("- 结论：未评审"), 20)
        self.assertNotIn("真实生成草稿：", result)
        self.assertNotIn("自动结果：pass", result)

    def test_observed_plan_unknown_metrics_and_unreviewed_rubric_are_distinct(self):
        self.run["cases"] = [self.observed_case()]
        result = packet.render_packet(self.run, self.catalog)
        for expected in ("观察到的主题", "观察到的任务", "观察到的产出", "观察到的完成标准",
                         "自动结果：pass", "模型、token 与费用：未知", "不适用（非流式接口", "观察覆盖：1/20"):
            self.assertIn(expected, result)
        self.assertEqual(result.count("- 结论：未评审"), 20)
        self.assertEqual(result.count("准则："), 100)
        self.assertEqual(result.count("没有此目标的独立观察"), 19)

    def test_rejects_wrong_dataset_duplicate_unknown_ids_and_mismatched_action(self):
        self.run["cases"] = [self.observed_case()]
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            packet.render_packet({**self.run, "dataset_sha256": "wrong"}, self.catalog)
        for cases in ([self.observed_case(), self.observed_case()],
                      [{**self.observed_case(), "case_id": "PL-99"}],
                      [{**self.observed_case(), "action": "cancel"}]):
            with self.assertRaises(ValueError):
                packet.render_packet({**self.run, "cases": cases}, self.catalog)

    def test_model_markdown_and_html_are_literal_data(self):
        observation = self.observed_case()
        raw = '![track](https://outside.example/pixel) <img src="https://outside.example/pixel">\n## forged\n```'
        observation["generated_draft"]["topics"][0]["tasks"][0]["title"] = raw
        result = packet.render_packet({**self.run, "cases": [observation]}, self.catalog)
        self.assertNotIn("![track](", result)
        self.assertNotIn("<img", result)
        self.assertNotIn("\n## forged", result)
        self.assertNotIn("```", result)
        self.assertIn("&lt;img", result)
        self.assertIn("\\!\\[track\\]", result)

    def test_private_files_only_input_unchanged_and_no_overwrite_as_json(self):
        output = packet.ROOT / "output"
        output.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=output) as folder, tempfile.TemporaryDirectory() as external:
            root = Path(folder)
            source = root / "run.json"
            original = json.dumps(self.run, ensure_ascii=False).encode()
            source.write_bytes(original)
            result = packet.write_packet(source, root / "review.md")
            self.assertTrue(result.is_file())
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(result.stat().st_mode & 0o777, 0o600)
            for before, after in ((Path(external) / "run.json", root / "no.md"),
                                  (source, Path(external) / "review.md"), (source, source)):
                with self.assertRaises(ValueError):
                    packet.write_packet(before, after)
            link = root / "outside"
            link.symlink_to(external, target_is_directory=True)
            with self.assertRaises(ValueError):
                packet.write_packet(source, link / "review.md")


if __name__ == "__main__":
    unittest.main()
