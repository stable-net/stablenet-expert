#!/usr/bin/env python3
"""Deterministic state.json operations for the core-dev pipeline.

The `state-machine` skill describes the pipeline's states and gates; this script applies
them. Every agent reads state.json to decide what to do next, so its writes must be the
same every time and must never leave a half-written file. A model editing JSON by hand
can do neither reliably.

Usage:
  state_machine.py init       --workspace DIR --ticket-id ID --ticket-type T --variant V
                              [--requirement-source jira|local] [--base-ref SHA]
                              [--base-policy current|latest]
  state_machine.py show       --workspace DIR
  state_machine.py transition --workspace DIR --from S --to S [--artifact PATH ...]
                              [--reason TEXT] [--repo-root DIR]
  state_machine.py update-step --workspace DIR --step-id N --status S
                              [--checkpoint JSON | --clear-checkpoint] [--commit SHA ...]
  state_machine.py log-failure --workspace DIR --entry JSON

Output: one JSON object on stdout. Exit code 0 on success, 1 when a transition is refused
(TRANSITION_BLOCKED or STATE_MISMATCH), 2 on a usage error or an unreadable state.json.
"""

from __future__ import annotations

import argparse
import datetime
import enum
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STATE_FILE = "state.json"
EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_USAGE = 2
# analysis.md shorter than this is treated as an empty placeholder, not an analysis.
MIN_ANALYSIS_CHARS = 200
# related-code.json keys the analyzer writes; at least one must be non-empty.
EVIDENCE_KEYS = ("pack", "ckv", "ckg", "impacts")
PASSING_RESULTS = frozenset({"PASS", "WARN"})
# git status runs on a local repository; 30 s only guards against a hung filesystem.
GIT_TIMEOUT_SECONDS = 30
DEFAULT_MAX_DESIGN_REVISIONS = 3
DEFAULT_MAX_EVAL_CYCLES = 3

Clock = Callable[[], datetime.datetime]
State = dict[str, Any]


class Stage(enum.StrEnum):
    """Pipeline states."""

    TICKET_INTAKE = "TICKET_INTAKE"
    ANALYSIS = "ANALYSIS"
    PLANNING = "PLANNING"
    DESIGN = "DESIGN"
    IMPLEMENTATION = "IMPLEMENTATION"
    EVALUATION = "EVALUATION"
    COMPLETION = "COMPLETION"
    BLOCKED = "BLOCKED"


class StepStatus(enum.StrEnum):
    """Status of one implementation step."""

    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"


STAGES_WITH_RECORD = [s for s in Stage if s is not Stage.BLOCKED]
TICKET_TYPES = ("feature", "bugfix", "code_review", "release")
VARIANTS = ("full", "review_only", "release")
REQUIREMENT_SOURCES = ("jira", "local")
BASE_POLICIES = ("current", "latest")

# Autonomy follows the entry point: a free-text run is unattended, a Jira run is not.
# auto_merge stays false in both; merge, push and tag keep their own gates.
AUTONOMY_BY_SOURCE: dict[str, dict[str, Any]] = {
    "local": {"mode": "auto", "on_blocked": "escalate", "auto_merge": False},
    "jira": {"mode": "interactive", "on_blocked": "halt", "auto_merge": False},
}


class StateError(Exception):
    """state.json is missing, unreadable, or does not have the expected shape."""


@dataclass(frozen=True, slots=True)
class Outcome:
    """Result of one command: the JSON to print and whether it succeeded."""

    payload: dict[str, Any]
    ok: bool = True


@dataclass(slots=True)
class GuardContext:
    """What a transition guard may look at."""

    workspace: Path
    state: State
    repo_root: Path | None
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def iso(now: datetime.datetime) -> str:
    """Return ``now`` as an ISO 8601 UTC string with a Z suffix."""
    return now.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state(workspace: Path) -> State:
    """Read state.json.

    Raises:
        StateError: when the file is missing, is not JSON, or lacks ``states``.
    """
    path = workspace / STATE_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise StateError(f"cannot read {path}: {err}") from err
    if not isinstance(data, dict) or not isinstance(data.get("states"), dict):
        raise StateError(f"{path} has no states object")
    return data


def save_state(workspace: Path, state: State) -> None:
    """Write state.json atomically: a reader sees the old file or the new one, never half."""
    workspace.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state.", suffix=".json", dir=workspace)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        Path(tmp).replace(workspace / STATE_FILE)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _git(args: Sequence[str]) -> str | None:
    """Run git and return stripped stdout, or None when git is missing or fails."""
    try:
        out = subprocess.run(["git", *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS, check=True)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip()


def _head_commit(repo: Path) -> str | None:
    return _git(["-C", str(repo), "rev-parse", "HEAD"])


def _empty_stage_records() -> dict[str, dict[str, Any]]:
    base: dict[str, Any] = {"status": "pending", "started_at": None, "completed_at": None, "artifacts": []}
    extra: dict[Stage, dict[str, Any]] = {
        Stage.TICKET_INTAKE: {"sensitive_check": None},
        Stage.ANALYSIS: {"reproduction_confirmed": False},
        Stage.DESIGN: {"revision": 0},
        Stage.IMPLEMENTATION: {
            "branch": None,
            "plan_progress": None,
            "commits": [],
            "reproduction_commit": None,
        },
        Stage.EVALUATION: {
            "results": {"unit_test": None, "lint": None, "security": None, "chainbench": None},
            "report_path": None,
            "cycle": 1,
            "failure_doc": None,
        },
    }
    records = {s.value: {**base, **extra.get(s, {})} for s in STAGES_WITH_RECORD}
    records[Stage.COMPLETION.value] = {
        "status": "pending",
        "pr_url": None,
        "merged_at": None,
        "merge_commit": None,
    }
    return records


def init_state(
    workspace: Path,
    ticket_id: str,
    ticket_type: str,
    variant: str,
    requirement_source: str,
    base_ref: str | None,
    base_policy: str,
    clock: Clock,
) -> Outcome:
    """Create state.json in TICKET_INTAKE. Refuses to overwrite an existing file."""
    if (workspace / STATE_FILE).exists():
        return Outcome({"error": "STATE_EXISTS", "path": str(workspace / STATE_FILE)}, ok=False)
    if base_ref is None:
        base_ref = _head_commit(Path.cwd())
    state: State = {
        "ticket_id": ticket_id,
        "created_at": iso(clock()),
        "workspace_dir": str(workspace),
        "ticket_type": ticket_type,
        "pipeline_variant": variant,
        "requirement_source": requirement_source,
        "current_state": Stage.TICKET_INTAKE.value,
        "current_agent": None,
        "states": _empty_stage_records(),
        "failure_log": [],
        "failure_summary": {"total_failures": 0, "by_state": {}, "by_type": {}, "recurring_patterns": []},
        "config": {
            "max_design_revisions": DEFAULT_MAX_DESIGN_REVISIONS,
            "max_eval_cycles": DEFAULT_MAX_EVAL_CYCLES,
            "base_ref": base_ref,
            "base_policy": base_policy,
            "autonomy": dict(AUTONOMY_BY_SOURCE[requirement_source]),
        },
    }
    save_state(workspace, state)
    return Outcome({"ok": True, "path": str(workspace / STATE_FILE), "state": state})


def show_state(workspace: Path) -> Outcome:
    """Return the current state record and a progress summary (skill 2.2)."""
    state = load_state(workspace)
    current = state.get("current_state")
    payload: dict[str, Any] = {
        "ticket_id": state.get("ticket_id"),
        "current_state": current,
        "current_agent": state.get("current_agent"),
        "state_record": state["states"].get(current),
        "failure_summary": state.get("failure_summary"),
    }
    progress = state["states"].get(Stage.IMPLEMENTATION.value, {}).get("plan_progress")
    if current == Stage.IMPLEMENTATION.value and progress:
        steps = progress.get("steps", [])
        nxt = next((s for s in steps if s.get("status") != StepStatus.COMPLETED), None)
        payload["plan_progress"] = {
            "total_steps": len(steps),
            "completed_steps": sum(1 for s in steps if s.get("status") == StepStatus.COMPLETED),
            "current_step": nxt.get("description") if nxt else None,
        }
    return Outcome(payload)


# --- transition guards ---------------------------------------------------------------


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _guard_intake(ctx: GuardContext) -> None:
    if not (ctx.workspace / "ticket.json").is_file():
        ctx.missing.append("ticket.json not found")
    check = ctx.state["states"][Stage.TICKET_INTAKE.value].get("sensitive_check") or {}
    # A block list, not an allow list: an entry point that writes a new result value
    # (NOT_SCANNED appeared when jira-gateway was retired) must not stall the pipeline.
    if isinstance(check, dict) and check.get("result") == "BLOCKED":
        ctx.missing.append("sensitive_check result is BLOCKED")


def _guard_analysis(ctx: GuardContext) -> None:
    analysis = ctx.workspace / "analysis.md"
    if not analysis.is_file():
        ctx.missing.append("analysis.md not found")
    elif len(analysis.read_text(encoding="utf-8")) <= MIN_ANALYSIS_CHARS:
        ctx.missing.append(f"analysis.md is {MIN_ANALYSIS_CHARS} characters or shorter")
    related = _read_json(ctx.workspace / "related-code.json")
    if related is None:
        ctx.missing.append("related-code.json not found or not JSON")
    elif not isinstance(related, dict) or not any(related.get(k) for k in EVIDENCE_KEYS):
        ctx.missing.append(f"related-code.json has none of {', '.join(EVIDENCE_KEYS)} non-empty")
    if ctx.state.get("ticket_type") == "bugfix":
        _guard_reproduction(ctx)


def _guard_reproduction(ctx: GuardContext) -> None:
    repro = _read_json(ctx.workspace / "reproduction.json")
    marker = ctx.state["states"][Stage.ANALYSIS.value].get("reproduction_confirmed") is True
    ok = (
        isinstance(repro, dict)
        and marker
        and repro.get("red_confirmed") is True
        and bool(repro.get("symptom_assertion"))
        and repro.get("symptom_red_confirmed") is True
    )
    if not ok:
        ctx.missing.append(
            "bugfix requires the TICKET SYMPTOM reproduced RED (reproduction.json + "
            "reproduction_confirmed + red_confirmed + symptom_assertion + symptom_red_confirmed); "
            "a sibling assertion failing while the symptom assertion passes is "
            "reproduction_inadequate, not a reproduction"
        )


def _guard_planning(ctx: GuardContext) -> None:
    plan = ctx.workspace / "plan.md"
    if not plan.is_file():
        ctx.missing.append("plan.md not found")
    elif not re.search(r"^## Step", plan.read_text(encoding="utf-8"), re.MULTILINE):
        ctx.missing.append("plan.md has no '## Step' header")


def _guard_design(ctx: GuardContext) -> None:
    if not sorted(ctx.workspace.glob("design-v*.md")):
        ctx.missing.append("no design-v*.md found")
    revision = ctx.state["states"][Stage.DESIGN.value].get("revision", 0)
    limit = ctx.state.get("config", {}).get("max_design_revisions", DEFAULT_MAX_DESIGN_REVISIONS)
    if revision > limit:
        ctx.missing.append(f"design revision {revision} exceeds max_design_revisions {limit}")


def _git_dirty_paths(repo_root: Path, workspace: Path) -> list[str] | None:
    """Return uncommitted paths outside the workspace, or None when git cannot answer."""
    args = ["-C", str(repo_root), "status", "--porcelain", "--", "."]
    try:
        rel = workspace.resolve().relative_to(repo_root.resolve())
        # The workspace holds state.json itself; it must not count as uncommitted work.
        args.append(f":(exclude){rel.as_posix()}")
    except ValueError:
        pass
    out = _git(args)
    return None if out is None else [line for line in out.splitlines() if line.strip()]


def _find_repo_root(workspace: Path) -> Path | None:
    out = _git(["-C", str(workspace), "rev-parse", "--show-toplevel"])
    return Path(out) if out else None


def _guard_implementation(ctx: GuardContext) -> None:
    progress = ctx.state["states"][Stage.IMPLEMENTATION.value].get("plan_progress") or {}
    steps = progress.get("steps") or []
    if not steps:
        ctx.missing.append("plan_progress has no steps")
    for step in steps:
        if step.get("status") != StepStatus.COMPLETED:
            ctx.missing.append(f"step {step.get('step_id')} is {step.get('status')}, not completed")
        if not step.get("commits"):
            ctx.missing.append(f"step {step.get('step_id')} has no commits")
    root = ctx.repo_root or _find_repo_root(ctx.workspace)
    dirty = _git_dirty_paths(root, ctx.workspace) if root else None
    if dirty is None:
        ctx.missing.append("cannot run git status in the target repository")
    elif dirty:
        ctx.missing.append(f"uncommitted changes: {', '.join(dirty[:5])}")


def _eval_results(ctx: GuardContext) -> dict[str, Any]:
    return ctx.state["states"][Stage.EVALUATION.value].get("results") or {}


def _guard_eval_pass(ctx: GuardContext) -> None:
    failing = {k: v for k, v in _eval_results(ctx).items() if v not in PASSING_RESULTS}
    if failing:
        ctx.missing.append(f"results not PASS/WARN: {json.dumps(failing, sort_keys=True)}")


def _guard_eval_fail(ctx: GuardContext) -> None:
    if "FAIL" not in _eval_results(ctx).values():
        ctx.missing.append("no evaluation result is FAIL")
    cycle = ctx.state["states"][Stage.EVALUATION.value].get("cycle", 1)
    limit = ctx.state.get("config", {}).get("max_eval_cycles", DEFAULT_MAX_EVAL_CYCLES)
    if cycle >= limit:
        ctx.missing.append(f"cycle {cycle} reached max_eval_cycles {limit}; transition to BLOCKED")
    logged = sum(1 for f in ctx.state.get("failure_log", []) if f.get("state") == Stage.EVALUATION.value)
    if logged != cycle:
        ctx.warnings.append(f"failure_log has {logged} EVALUATION entries but cycle is {cycle}")


GUARDS: dict[tuple[Stage, Stage], Callable[[GuardContext], None]] = {
    (Stage.TICKET_INTAKE, Stage.ANALYSIS): _guard_intake,
    (Stage.ANALYSIS, Stage.PLANNING): _guard_analysis,
    (Stage.PLANNING, Stage.DESIGN): _guard_planning,
    (Stage.DESIGN, Stage.IMPLEMENTATION): _guard_design,
    (Stage.IMPLEMENTATION, Stage.EVALUATION): _guard_implementation,
    (Stage.EVALUATION, Stage.COMPLETION): _guard_eval_pass,
    (Stage.EVALUATION, Stage.ANALYSIS): _guard_eval_fail,
}


def transition(
    workspace: Path,
    from_state: Stage,
    to_state: Stage,
    artifacts: Sequence[str],
    reason: str | None,
    repo_root: Path | None,
    clock: Clock,
) -> Outcome:
    """Check the gate for ``from_state -> to_state`` and apply it (skill 2.3)."""
    state = load_state(workspace)
    if state.get("current_state") != from_state.value:
        return Outcome(
            {"error": "STATE_MISMATCH", "expected": from_state.value, "actual": state.get("current_state")},
            ok=False,
        )
    ctx = GuardContext(workspace=workspace, state=state, repo_root=repo_root)
    if to_state is Stage.BLOCKED:
        # Limits are one way into BLOCKED; an unobtainable reproduction or an unserviceable
        # backend are others. What every path must leave behind is the reason.
        if not reason:
            ctx.missing.append("a transition to BLOCKED needs --reason")
    else:
        guard = GUARDS.get((from_state, to_state))
        if guard is None:
            ctx.missing.append(f"no transition {from_state.value} -> {to_state.value} is defined")
        else:
            guard(ctx)
    if ctx.missing:
        return Outcome(
            {
                "error": "TRANSITION_BLOCKED",
                "missing": ctx.missing,
                "warnings": ctx.warnings,
                "from": from_state.value,
                "to": to_state.value,
            },
            ok=False,
        )

    now = iso(clock())
    src = state["states"][from_state.value]
    src["status"] = "completed" if to_state is not Stage.BLOCKED else src.get("status", "in_progress")
    src["completed_at"] = now if to_state is not Stage.BLOCKED else src.get("completed_at")
    src["artifacts"] = list(dict.fromkeys([*src.get("artifacts", []), *artifacts]))
    if to_state is Stage.BLOCKED:
        state["block_reason"] = reason
        state["blocked_from"] = from_state.value
    else:
        dst = state["states"][to_state.value]
        dst["status"] = "in_progress"
        dst["started_at"] = now
    state["current_state"] = to_state.value
    save_state(workspace, state)
    return Outcome({"ok": True, "new_state": to_state.value, "warnings": ctx.warnings})


def update_step(
    workspace: Path,
    step_id: int,
    status: StepStatus,
    checkpoint: dict[str, Any] | None,
    clear_checkpoint: bool,
    commits: Sequence[str],
    clock: Clock,
) -> Outcome:
    """Update one implementation step (skill 2.4)."""
    state = load_state(workspace)
    impl = state["states"][Stage.IMPLEMENTATION.value]
    steps = (impl.get("plan_progress") or {}).get("steps") or []
    step = next((s for s in steps if s.get("step_id") == step_id), None)
    if step is None:
        return Outcome({"error": "STEP_NOT_FOUND", "step_id": step_id}, ok=False)
    now = iso(clock())
    step["status"] = status.value
    if status is StepStatus.IN_PROGRESS and not step.get("started_at"):
        step["started_at"] = now
    if status is StepStatus.COMPLETED:
        step["completed_at"] = now
        step["last_checkpoint"] = None
    if clear_checkpoint:
        step["last_checkpoint"] = None
    elif checkpoint is not None:
        step["last_checkpoint"] = checkpoint
    step["commits"] = list(dict.fromkeys([*step.get("commits", []), *commits]))
    impl["commits"] = list(dict.fromkeys([*impl.get("commits", []), *commits]))
    save_state(workspace, state)
    return Outcome({"ok": True, "step_id": step_id, "new_status": status.value})


_PATH = re.compile(r"[\w./-]+\.\w+")
_LINE_SUFFIX = re.compile(r":\d+(:\d+)?$")
_WORD = re.compile(r"[a-z]+")
# Joining words that say nothing about the failure; dropping them keeps keys stable.
_STOPWORDS = frozenset({"in", "at", "the", "of", "a", "an", "on", "for", "to", "from", "with"})
_KEY_WORDS = 3


def pattern_key(summary: str) -> str:
    """Normalise a failure summary into a recurring-pattern key.

    Lower-cases, drops numbers, hashes and line suffixes, and keeps the first three content
    words plus the first file path: "nil pointer in consensus/wbft.go:123" becomes
    "nil_pointer:consensus/wbft.go".
    """
    text = summary.lower()
    path_match = _PATH.search(text)
    path = _LINE_SUFFIX.sub("", path_match.group(0)) if path_match else ""
    head = text[: path_match.start()] if path_match else text
    words = [w for w in _WORD.findall(re.sub(r"0x[0-9a-f]+|\d+", " ", head)) if w not in _STOPWORDS]
    key = "_".join(words[:_KEY_WORDS])
    return f"{key}:{path}" if path else key


def log_failure(workspace: Path, entry: dict[str, Any], clock: Clock) -> Outcome:
    """Append a failure and update the summary and recurring patterns (skill 2.5)."""
    state = load_state(workspace)
    log = state.setdefault("failure_log", [])
    entry = dict(entry)
    entry.setdefault("id", f"fail-{len(log) + 1:03d}")
    entry.setdefault("occurred_at", iso(clock()))
    log.append(entry)

    summary = state.setdefault(
        "failure_summary", {"total_failures": 0, "by_state": {}, "by_type": {}, "recurring_patterns": []}
    )
    summary["total_failures"] = summary.get("total_failures", 0) + 1
    st = str(entry.get("state"))
    summary.setdefault("by_state", {})[st] = summary["by_state"].get(st, 0) + 1
    outcome = entry.get("actual_outcome") or {}
    kind = str(outcome.get("type"))
    summary.setdefault("by_type", {})[kind] = summary["by_type"].get(kind, 0) + 1

    key = pattern_key(str(outcome.get("summary", "")))
    patterns = summary.setdefault("recurring_patterns", [])
    existing = next((p for p in patterns if p.get("pattern") == key), None)
    if existing is not None:
        existing["occurrences"] += 1
        existing["failure_ids"].append(entry["id"])
    else:
        same = [f["id"] for f in log if pattern_key(str((f.get("actual_outcome") or {}).get("summary", ""))) == key]
        if key and len(same) >= 2:
            patterns.append({"pattern": key, "occurrences": len(same), "failure_ids": same})
    save_state(workspace, state)
    return Outcome({"ok": True, "failure_id": entry["id"]})


# --- CLI -----------------------------------------------------------------------------


def _json_arg(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError as err:
        raise argparse.ArgumentTypeError(f"not valid JSON: {err}") from err


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init")
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--ticket-id", required=True)
    p.add_argument("--ticket-type", required=True, choices=TICKET_TYPES)
    p.add_argument("--variant", required=True, choices=VARIANTS)
    p.add_argument("--requirement-source", default="jira", choices=REQUIREMENT_SOURCES)
    p.add_argument("--base-ref")
    p.add_argument("--base-policy", default="current", choices=BASE_POLICIES)

    p = sub.add_parser("show")
    p.add_argument("--workspace", type=Path, required=True)

    p = sub.add_parser("transition")
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--from", dest="from_state", required=True, type=Stage)
    p.add_argument("--to", dest="to_state", required=True, type=Stage)
    p.add_argument("--artifact", action="append", default=[])
    p.add_argument("--reason")
    p.add_argument("--repo-root", type=Path)

    p = sub.add_parser("update-step")
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--step-id", type=int, required=True)
    p.add_argument("--status", type=StepStatus, required=True)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--checkpoint", type=_json_arg)
    group.add_argument("--clear-checkpoint", action="store_true")
    p.add_argument("--commit", action="append", default=[])

    p = sub.add_parser("log-failure")
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--entry", type=_json_arg, required=True)
    return parser


def dispatch(args: argparse.Namespace, clock: Clock) -> Outcome:
    """Run the parsed command."""
    ws: Path = args.workspace
    if args.command == "init":
        return init_state(
            ws,
            args.ticket_id,
            args.ticket_type,
            args.variant,
            args.requirement_source,
            args.base_ref,
            args.base_policy,
            clock,
        )
    if args.command == "show":
        return show_state(ws)
    if args.command == "transition":
        return transition(ws, args.from_state, args.to_state, args.artifact, args.reason, args.repo_root, clock)
    if args.command == "update-step":
        return update_step(ws, args.step_id, args.status, args.checkpoint, args.clear_checkpoint, args.commit, clock)
    if not isinstance(args.entry, dict):
        raise StateError("--entry must be a JSON object")
    return log_failure(ws, args.entry, clock)


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    args = _parser().parse_args(argv)
    try:
        outcome = dispatch(args, _utc_now)
    except StateError as err:
        sys.stdout.write(json.dumps({"error": "STATE_INVALID", "detail": str(err)}) + "\n")
        return EXIT_USAGE
    sys.stdout.write(json.dumps(outcome.payload, ensure_ascii=False) + "\n")
    return EXIT_OK if outcome.ok else EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
