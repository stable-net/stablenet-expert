#!/usr/bin/env python3
"""Tests for pr_sanitize.py.

The properties under test: the same input always gives the same verdict, a blocked scan
never returns the original text, a problem with the policy file blocks publication, and no
matched value reaches the output or the log. Test patterns are synthetic so the test file
itself carries nothing a secret scanner would flag.
"""

import datetime
import io
import json
import random
import string
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import pr_sanitize as ps  # noqa: E402

BUNDLED = _SCRIPTS.parent / "patterns.json"
FIXED_NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)

POLICY = {
    "version": "test",
    "patterns": [
        {"id": "stop_word", "regex": "STOP-[0-9]{4}", "action": "block"},
        {"id": "tok", "regex": "TOK-[0-9]{4}", "action": "redact"},
        {"id": "tok_long", "regex": "TOK-[0-9]{4}-[A-Z]{3}", "action": "redact"},
        {"id": "note", "regex": "NOTE-[0-9]+", "action": "warn"},
        {
            "id": "entropy",
            "type": "entropy",
            "threshold": 4.0,
            "min_length": 20,
            "max_length": 200,
            "action": "warn",
            "exclude_patterns": ["^[a-f0-9]+$"],
        },
    ],
    "config": {"redact_replacement": "[REDACTED:{pattern_id}]", "max_scan_size_bytes": 64},
}


def _policy(data: dict | None = None) -> ps.Policy:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "patterns.json"
        path.write_text(json.dumps(data or POLICY))
        return ps.load_policy(path)


class TestScan(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = _policy()

    def test_verdicts(self) -> None:
        cases = [
            ("clean", "nothing to see", ps.Verdict.CLEAN, "nothing to see"),
            ("empty", "", ps.Verdict.CLEAN, ""),
            ("redact", "use TOK-1234 now", ps.Verdict.REDACTED, "use [REDACTED:tok] now"),
            ("block wins over redact", "TOK-1234 STOP-0001", ps.Verdict.BLOCKED, ""),
            ("warn only", "see NOTE-7", ps.Verdict.CLEAN, "see NOTE-7"),
        ]
        for name, text, verdict, out in cases:
            with self.subTest(name):
                result = ps.scan(text, self.policy)
                self.assertIs(result.verdict, verdict)
                self.assertEqual(result.text, out)

    def test_blocked_never_returns_original(self) -> None:
        result = ps.scan("secret STOP-0001 here", self.policy)
        self.assertFalse(result.ok)
        self.assertEqual(result.text, "")
        self.assertEqual(result.blocked_patterns, ("stop_word",))

    def test_overlap_keeps_outer_and_leaks_nothing(self) -> None:
        result = ps.scan("x TOK-1234-ABC y", self.policy)
        self.assertEqual(result.text, "x [REDACTED:tok_long] y")
        self.assertEqual(result.redacted_count, 1)
        self.assertNotIn("ABC", result.text)

    def test_warning_ids_are_listed(self) -> None:
        result = ps.scan("NOTE-1 NOTE-2", self.policy)
        self.assertEqual(result.warnings, ("warn:note",))

    def test_entropy_flags_random_token_but_not_excluded_hex(self) -> None:
        # Built at run time from a fixed seed so the file holds no key-shaped literal
        # (a secret scanner would flag one); 20 distinct characters clear the 4.0 threshold.
        alphabet = string.ascii_letters + string.digits
        random_token = "".join(random.Random(7).sample(alphabet, 20))
        self.assertGreaterEqual(ps.shannon_entropy(random_token), 4.0)
        self.assertIn("warn:entropy", ps.scan(f"value {random_token}", self.policy).warnings)
        hex_token = "0123456789abcdef0123"
        self.assertNotIn("warn:entropy", ps.scan(hex_token, self.policy).warnings)

    def test_oversize_payload_is_blocked(self) -> None:
        result = ps.scan("a" * 65, self.policy)
        self.assertEqual(result.blocked_patterns, ("payload_too_large",))

    def test_same_input_same_output(self) -> None:
        text = "TOK-1111 NOTE-3 TOK-2222"
        self.assertEqual(ps.scan(text, self.policy), ps.scan(text, self.policy))


class TestPolicy(unittest.TestCase):
    def test_bad_regex_is_skipped_with_warning(self) -> None:
        data = json.loads(json.dumps(POLICY))
        data["patterns"].append({"id": "broken", "regex": "(", "action": "redact"})
        result = ps.scan("TOK-1234", _policy(data))
        self.assertIn("warn:regex_compile_failed:broken", result.warnings)
        self.assertIs(result.verdict, ps.Verdict.REDACTED)

    def test_invalid_policy_raises(self) -> None:
        for name, content in [
            ("not json", "{"),
            ("no patterns", "{}"),
            ("unknown action", json.dumps({"patterns": [{"id": "a", "regex": "a", "action": "drop"}]})),
        ]:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "p.json"
                path.write_text(content)
                with self.assertRaises(ps.PolicyError) as ctx:
                    ps.load_policy(path)
                self.assertEqual(ctx.exception.reason, "patterns_file_invalid")

    def test_bundled_policy_compiles_completely(self) -> None:
        policy = ps.load_policy(BUNDLED)
        self.assertEqual(policy.compile_failures, ())
        self.assertGreater(len(policy.detectors), 0)


class TestRun(unittest.TestCase):
    def test_missing_policy_blocks(self) -> None:
        original = ps.find_patterns_file
        ps.find_patterns_file = lambda *_: None
        try:
            result = ps.run("hello", "pr_body", None, None, lambda: FIXED_NOW)
        finally:
            ps.find_patterns_file = original
        self.assertEqual(result.blocked_patterns, ("patterns_file_missing",))
        self.assertEqual(result.text, "")

    def test_log_names_ids_not_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "patterns.json"
            policy_path.write_text(json.dumps(POLICY))
            log_dir = Path(tmp) / "logs"
            ps.run("TOK-9876", "pr_body", policy_path, log_dir, lambda: FIXED_NOW)
            line = (log_dir / ps.LOG_FILE).read_text()
        self.assertIn("ctx=pr_body result=REDACTED", line)
        self.assertIn("patterns_redacted=tok", line)
        self.assertNotIn("9876", line)

    def test_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / "patterns.json"
            policy_path.write_text(json.dumps(POLICY))
            for text, code, verdict in [("fine", 0, "CLEAN"), ("STOP-1234", 1, "BLOCKED")]:
                with self.subTest(verdict):
                    src = Path(tmp) / "in.txt"
                    src.write_text(text)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = ps.main(["--context", "t", "--input", str(src), "--patterns", str(policy_path)])
                    self.assertEqual(rc, code)
                    self.assertEqual(json.loads(buf.getvalue())["scan_result"], verdict)


if __name__ == "__main__":
    unittest.main()
