#!/usr/bin/env python3
"""Tests for state_machine.py.

The properties under test: each gate refuses exactly when its documented condition is not
met, a refused transition leaves state.json unchanged, BLOCKED always records a reason, and
the failure summary and recurring patterns are derived the same way every time.
"""

import datetime
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import state_machine as sm  # noqa: E402

FIXED_NOW = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)


def clock() -> datetime.datetime:
    return FIXED_NOW


class Workspace:
    """A temporary workspace with a fresh state.json."""

    def __init__(self, ticket_type: str = "feature") -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name) / "ws"
        out = sm.init_state(self.dir, "T-1", ticket_type, "full", "jira", "abc123", "current", clock)
        assert out.ok

    def close(self) -> None:
        self._tmp.cleanup()

    def state(self) -> dict:
        return sm.load_state(self.dir)

    def edit(self, fn) -> None:
        state = self.state()
        fn(state)
        sm.save_state(self.dir, state)

    def write(self, name: str, content: str) -> None:
        (self.dir / name).write_text(content)

    def move(self, to: sm.Stage) -> sm.Outcome:
        current = sm.Stage(self.state()["current_state"])
        return sm.transition(self.dir, current, to, [], None, None, clock)


class TestInit(unittest.TestCase):
    def test_defaults_and_autonomy(self) -> None:
        for source, mode in [("jira", "interactive"), ("local", "auto")]:
            with self.subTest(source), tempfile.TemporaryDirectory() as tmp:
                ws = Path(tmp)
                sm.init_state(ws, "T", "feature", "full", source, "abc", "current", clock)
                state = sm.load_state(ws)
                self.assertEqual(state["current_state"], "TICKET_INTAKE")
                self.assertEqual(state["config"]["autonomy"]["mode"], mode)
                self.assertFalse(state["config"]["autonomy"]["auto_merge"])
                self.assertEqual(state["created_at"], "2026-01-02T03:04:05Z")
                self.assertTrue(all(r["status"] == "pending" for r in state["states"].values()))

    def test_refuses_to_overwrite(self) -> None:
        ws = Workspace()
        try:
            out = sm.init_state(ws.dir, "T-2", "feature", "full", "jira", None, "current", clock)
            self.assertFalse(out.ok)
            self.assertEqual(ws.state()["ticket_id"], "T-1")
        finally:
            ws.close()


class TestTransitions(unittest.TestCase):
    def setUp(self) -> None:
        self.ws = Workspace()

    def tearDown(self) -> None:
        self.ws.close()

    def test_mismatch_is_refused(self) -> None:
        out = sm.transition(self.ws.dir, sm.Stage.ANALYSIS, sm.Stage.PLANNING, [], None, None, clock)
        self.assertEqual(out.payload["error"], "STATE_MISMATCH")

    def test_refusal_leaves_file_unchanged(self) -> None:
        before = (self.ws.dir / sm.STATE_FILE).read_text()
        out = self.ws.move(sm.Stage.ANALYSIS)
        self.assertEqual(out.payload["missing"], ["ticket.json not found"])
        self.assertEqual((self.ws.dir / sm.STATE_FILE).read_text(), before)

    def test_intake_blocks_only_on_blocked_scan(self) -> None:
        self.ws.write("ticket.json", "{}")
        for result, allowed in [("BLOCKED", False), ("NOT_SCANNED", True)]:
            with self.subTest(result):
                self.ws.edit(lambda s: s["states"]["TICKET_INTAKE"].update(sensitive_check={"result": result}))
                if not allowed:
                    self.assertFalse(self.ws.move(sm.Stage.ANALYSIS).ok)
                else:
                    out = self.ws.move(sm.Stage.ANALYSIS)
                    self.assertTrue(out.ok, out.payload)
                    state = self.ws.state()
                    self.assertEqual(state["states"]["TICKET_INTAKE"]["status"], "completed")
                    self.assertEqual(state["states"]["ANALYSIS"]["status"], "in_progress")

    def _to_analysis(self) -> None:
        self.ws.write("ticket.json", "{}")
        self.assertTrue(self.ws.move(sm.Stage.ANALYSIS).ok)

    def test_analysis_needs_substantive_artifacts(self) -> None:
        self._to_analysis()
        self.ws.write("analysis.md", "short")
        self.ws.write("related-code.json", json.dumps({"results": [1]}))
        missing = self.ws.move(sm.Stage.PLANNING).payload["missing"]
        self.assertEqual(len(missing), 2)
        self.ws.write("analysis.md", "x" * 201)
        self.ws.write("related-code.json", json.dumps({"pack": {"a": 1}}))
        self.assertTrue(self.ws.move(sm.Stage.PLANNING).ok)

    def test_bugfix_needs_symptom_red(self) -> None:
        self.ws.close()
        self.ws = Workspace("bugfix")
        self._to_analysis()
        self.ws.write("analysis.md", "x" * 201)
        self.ws.write("related-code.json", json.dumps({"ckg": [1]}))
        repro = {"red_confirmed": True, "symptom_assertion": "rejects tx", "symptom_red_confirmed": False}
        self.ws.write("reproduction.json", json.dumps(repro))
        self.ws.edit(lambda s: s["states"]["ANALYSIS"].update(reproduction_confirmed=True))
        self.assertFalse(self.ws.move(sm.Stage.PLANNING).ok)
        repro["symptom_red_confirmed"] = True
        self.ws.write("reproduction.json", json.dumps(repro))
        self.assertTrue(self.ws.move(sm.Stage.PLANNING).ok)

    def test_blocked_requires_reason_and_records_it(self) -> None:
        self.assertFalse(self.ws.move(sm.Stage.BLOCKED).ok)
        out = sm.transition(
            self.ws.dir, sm.Stage.TICKET_INTAKE, sm.Stage.BLOCKED, [], "reproduction_unobtainable", None, clock
        )
        self.assertTrue(out.ok)
        state = self.ws.state()
        self.assertEqual(state["current_state"], "BLOCKED")
        self.assertEqual(state["block_reason"], "reproduction_unobtainable")
        self.assertEqual(state["blocked_from"], "TICKET_INTAKE")

    def test_undefined_transition_is_refused(self) -> None:
        out = self.ws.move(sm.Stage.COMPLETION)
        self.assertIn("no transition", out.payload["missing"][0])

    def test_evaluation_gates(self) -> None:
        def at_eval(results: dict, cycle: int = 1) -> None:
            def apply(s: dict) -> None:
                s["current_state"] = "EVALUATION"
                s["states"]["EVALUATION"].update(results=results, cycle=cycle)
            self.ws.edit(apply)

        at_eval({"unit_test": "PASS", "lint": "WARN", "security": None, "chainbench": "PASS"})
        self.assertFalse(self.ws.move(sm.Stage.COMPLETION).ok)
        at_eval({"unit_test": "PASS", "lint": "WARN", "security": "PASS", "chainbench": "PASS"})
        self.assertTrue(self.ws.move(sm.Stage.COMPLETION).ok)

        at_eval({"unit_test": "FAIL"}, cycle=3)
        self.assertFalse(self.ws.move(sm.Stage.ANALYSIS).ok)
        at_eval({"unit_test": "FAIL"}, cycle=1)
        out = self.ws.move(sm.Stage.ANALYSIS)
        self.assertTrue(out.ok)
        self.assertEqual(len(out.payload["warnings"]), 1)  # failure_log empty but cycle 1


class TestImplementationGate(unittest.TestCase):
    def test_steps_and_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            ws = repo / ".stablenet-expert" / "t"
            sm.init_state(ws, "T", "feature", "full", "jira", "abc", "current", clock)
            state = sm.load_state(ws)
            state["current_state"] = "IMPLEMENTATION"
            state["states"]["IMPLEMENTATION"]["plan_progress"] = {
                "total_steps": 1,
                "steps": [{"step_id": 1, "status": "in_progress", "commits": []}],
            }
            sm.save_state(ws, state)

            def go() -> sm.Outcome:
                return sm.transition(ws, sm.Stage.IMPLEMENTATION, sm.Stage.EVALUATION, [], None, repo, clock)

            self.assertEqual(len(go().payload["missing"]), 2)
            sm.update_step(ws, 1, sm.StepStatus.COMPLETED, None, False, ["c1"], clock)
            # Only the workspace (state.json) is untracked, and it is excluded.
            out = go()
            self.assertTrue(out.ok, out.payload)


class TestSteps(unittest.TestCase):
    def test_update_step(self) -> None:
        ws = Workspace()
        try:
            ws.edit(lambda s: s["states"]["IMPLEMENTATION"].update(
                plan_progress={"total_steps": 1, "steps": [{"step_id": 1, "status": "pending", "commits": []}]}
            ))
            self.assertFalse(sm.update_step(ws.dir, 9, sm.StepStatus.COMPLETED, None, False, [], clock).ok)
            sm.update_step(ws.dir, 1, sm.StepStatus.IN_PROGRESS, {"reason": "token_limit"}, False, ["a"], clock)
            sm.update_step(ws.dir, 1, sm.StepStatus.COMPLETED, None, False, ["a", "b"], clock)
            impl = ws.state()["states"]["IMPLEMENTATION"]
            step = impl["plan_progress"]["steps"][0]
            self.assertEqual(step["commits"], ["a", "b"])
            self.assertEqual(impl["commits"], ["a", "b"])
            self.assertIsNone(step["last_checkpoint"])
            self.assertEqual(step["started_at"], "2026-01-02T03:04:05Z")
        finally:
            ws.close()


class TestFailures(unittest.TestCase):
    def test_pattern_key(self) -> None:
        cases = [
            ("nil pointer in consensus/wbft.go:123", "nil_pointer:consensus/wbft.go"),
            ("panic: nil pointer at 0xdeadbeef", "panic_nil_pointer"),
            ("Build failed", "build_failed"),
        ]
        for summary, key in cases:
            with self.subTest(summary):
                self.assertEqual(sm.pattern_key(summary), key)

    def test_log_failure_summary_and_patterns(self) -> None:
        ws = Workspace()
        try:
            entry = {"state": "EVALUATION", "actual_outcome": {"type": "test_failure", "summary": "nil pointer in a/b.go:1"}}
            sm.log_failure(ws.dir, entry, clock)
            self.assertEqual(ws.state()["failure_summary"]["recurring_patterns"], [])
            out = sm.log_failure(ws.dir, {**entry, "actual_outcome": {**entry["actual_outcome"], "summary": "nil pointer in a/b.go:99"}}, clock)
            self.assertEqual(out.payload["failure_id"], "fail-002")
            sm.log_failure(ws.dir, entry, clock)
            summary = ws.state()["failure_summary"]
            self.assertEqual(summary["total_failures"], 3)
            self.assertEqual(summary["by_state"], {"EVALUATION": 3})
            self.assertEqual(summary["by_type"], {"test_failure": 3})
            self.assertEqual(
                summary["recurring_patterns"],
                [{"pattern": "nil_pointer:a/b.go", "occurrences": 3, "failure_ids": ["fail-001", "fail-002", "fail-003"]}],
            )
        finally:
            ws.close()


class TestCli(unittest.TestCase):
    def test_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = str(Path(tmp) / "ws")
            runs = [
                (["init", "--workspace", ws, "--ticket-id", "T", "--ticket-type", "feature", "--variant", "full", "--base-ref", "x"], 0),
                (["transition", "--workspace", ws, "--from", "TICKET_INTAKE", "--to", "ANALYSIS"], 1),
                (["show", "--workspace", str(Path(tmp) / "absent")], 2),
            ]
            for argv, code in runs:
                with self.subTest(argv[0]):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(sm.main(argv), code)


if __name__ == "__main__":
    unittest.main()
