"""同一条凭据无论在哪里分片，检查结果都应相同，且不得提前输出凭据头。"""

import json
import os
import unittest
from unittest.mock import patch

from src.agent.chat_guardrails import (
    MAX_OUTPUT_CHARS, GuardrailViolation, OutputGuard, check_input,
    check_output, guardrail_version, validate_guardrails,
)


MODE = "GATEWAY_GUARDRAIL_MODE"
DENY = "GATEWAY_GUARDRAIL_DENY_JSON"


def credentials():
    return [
        ("sk-" + "a" * 16, "credential"),
        ("sk-proj-" + "N" * 16, "credential"),
        ("github_pat_" + "x" * 16, "credential"),
        ("ghp_" + "y" * 16, "credential"),
        ("AKIA" + "B" * 16, "credential"),
        ("ASIA" + "B" * 16, "credential"),
        ("BeArEr" + "\t" * 32 + "aB-._~/+12z0", "credential"),
        ("Bearer " + "B" * 13, "credential"),
        ("-----BEGIN " + "RSA PRIVATE KEY-----", "private_key"),
        ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", "private_key"),
        ("-----BEGIN " + "ENCRYPTED PRIVATE KEY-----", "private_key"),
        ("-----BEGIN " + "PRIVATE KEY-----", "private_key"),
    ]


class ChatGuardrailTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {MODE: "stream", DENY: "[]"}))

    def test_input_and_complete_output_redact_violation(self):
        for sample, reason in credentials():
            for fn, code in ((check_input, "CHAT_INPUT_BLOCKED"), (check_output, "CHAT_OUTPUT_BLOCKED")):
                with self.subTest(reason=reason, code=code), self.assertRaises(GuardrailViolation) as caught:
                    fn("前文" + sample + "后文")
                error = caught.exception
                self.assertEqual((error.code, error.reason), (code, reason))
                self.assertNotIn(sample, str(error))
                self.assertNotIn(sample, repr(error))

    def test_every_split_point_and_characterwise_never_release_sensitive_prefix(self):
        os.environ[DENY] = json.dumps(["项目代号X", "STRASSE", "双" * 128])
        for sample, reason in credentials() + [
            ("项目代号x", "policy"), ("Straße", "policy"), ("双" * 128, "policy"),
        ]:
            for i in range(len(sample) + 2):
                chunks = [sample[:i], sample[i:]] if i <= len(sample) else list(sample)
                guard = OutputGuard()
                prefix = "已公开的正文。"
                released = guard.feed(prefix)
                with self.subTest(reason=reason, split=i), self.assertRaises(GuardrailViolation) as caught:
                    for part in chunks:
                        released += guard.feed(part)
                self.assertEqual(caught.exception.code, "CHAT_OUTPUT_BLOCKED")
                self.assertEqual(caught.exception.reason, reason)
                self.assertEqual(released, prefix)
                self.assertEqual(guard.finish(), "")
                with self.assertRaises(RuntimeError):
                    guard.feed("禁止继续输出")

    def test_partial_builtin_and_longer_policy_prefix_overlap(self):
        term = "甲" * 75 + "sk-" + "乙" * 32
        os.environ[DENY] = json.dumps([term])
        guard = OutputGuard()
        self.assertEqual(guard.feed("正文" + term[:-1]), "正文")
        with self.assertRaises(GuardrailViolation):
            guard.feed(term[-1])

    def test_stream_returns_plain_chinese_immediately_and_preserves_original(self):
        os.environ[DENY] = json.dumps(["敏感字段", "avoid_token"])
        guard = OutputGuard()
        self.assertEqual(guard.feed("正常中文👋"), "正常中文👋")
        self.assertEqual(guard.feed("备注：敏感"), "备注：")
        self.assertEqual(guard.feed("度"), "敏感度")
        content = "保持\n原文 ß, Bearer 示例、sk-短例，末尾为 avoid_t"
        emitted = "".join(guard.feed(char) for char in content)
        self.assertEqual(emitted + guard.finish(), content)
        self.assertEqual(guard.finish(), "")

    def test_buffer_only_releases_once_if_all_chunks_pass(self):
        os.environ[MODE] = "buffer"
        guard = OutputGuard()
        for part in ("回答", "A", "", "B"):
            self.assertEqual(guard.feed(part), "")
        self.assertEqual(guard.finish(), "回答AB")
        self.assertEqual(guard.finish(), "")
        guard = OutputGuard()
        self.assertEqual(guard.feed("正常前文。sk-"), "")
        with self.assertRaises(GuardrailViolation):
            guard.feed("B" * 20)
        self.assertEqual(guard.finish(), "")

    def test_complete_answer_is_checked_even_if_tokens_differ(self):
        guard = OutputGuard()
        self.assertEqual(guard.feed("已完成"), "已完成")
        with self.assertRaises(GuardrailViolation):
            check_output("已完成" + credentials()[0][0])

    def test_live_guard_holds_snapshot_and_version_separates_caches(self):
        os.environ[DENY] = json.dumps(["禁止事项", "STRASSE"])
        first = guardrail_version()
        self.assertNotIn("禁止事项", first)
        guard = OutputGuard()
        self.assertEqual(guard.feed("禁止"), "")
        os.environ[DENY] = json.dumps(["straße", "禁止事项", "禁止事项"])
        self.assertEqual(guardrail_version(), first)
        os.environ[MODE] = "buffer"
        self.assertNotEqual(guardrail_version(), first)
        os.environ.update({MODE: "stream", DENY: "[]"})
        self.assertNotEqual(guardrail_version(), first)
        self.assertIsNone(check_input("禁止事项"))
        with self.assertRaises(GuardrailViolation):
            guard.feed("事项")

    def test_custom_words_are_literal_and_case_folded(self):
        os.environ[DENY] = json.dumps(["[A-Z].*", "用户代号ß"])
        self.assertIsNone(check_input("敏感度测试 Alpha"))
        for sample in ("[a-z].*", "用户代号SS"):
            with self.assertRaises(GuardrailViolation) as caught:
                check_input(sample)
            self.assertEqual(caught.exception.reason, "policy")

    def test_configuration_errors_omit_settings_and_cannot_disable_checks(self):
        for raw in ("", "{", "{}", "null", "0", "[null]", '["  "]', '[""]', '["\\u0000"]',
                    '["\\ud800"]', json.dumps(["词"] * 65), json.dumps(["长" * 129])):
            os.environ[DENY] = raw
            with self.assertRaises(ValueError):
                validate_guardrails()
        os.environ[DENY] = json.dumps(["private-setting", 1])
        with self.assertRaises(ValueError) as caught:
            OutputGuard()
        self.assertNotIn("private-setting", repr(caught.exception))
        os.environ.update({MODE: "off", DENY: "[]"})
        with self.assertRaises(ValueError):
            validate_guardrails()
        del os.environ[MODE], os.environ[DENY]
        validate_guardrails()
        self.assertEqual(OutputGuard().feed("你好"), "你好")

    def test_limits_prevent_unbounded_segments_or_whitespace_lookahead(self):
        safe = "安" * MAX_OUTPUT_CHARS
        self.assertIsNone(check_output(safe))
        for mode in ("buffer", "stream"):
            os.environ[MODE] = mode
            guard = OutputGuard()
            guard.feed(safe[:-1])
            guard.feed("安")
            with self.assertRaises(GuardrailViolation) as caught:
                guard.feed("多")
            self.assertEqual(caught.exception.reason, "output_limit")
            self.assertEqual(guard.finish(), "")
        with self.assertRaises(GuardrailViolation) as caught:
            check_output(safe + "多")
        self.assertEqual(caught.exception.reason, "output_limit")
        with self.assertRaises(GuardrailViolation):
            check_input("bearer" + " " * 32_000)

    def test_invalid_text_is_never_released(self):
        for invalid in (None, b"text", "a\x00b", "无效\ud800"):
            for fn in (check_input, check_output, OutputGuard().feed):
                with self.assertRaises(GuardrailViolation) as caught:
                    fn(invalid)
                self.assertEqual(caught.exception.reason, "invalid_text")


if __name__ == "__main__":
    unittest.main()
