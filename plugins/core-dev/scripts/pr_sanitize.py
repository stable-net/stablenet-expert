#!/usr/bin/env python3
"""Scrub text that is about to be published (PR body, commit body, Jira comment).

This is the deterministic half of the `pr-sanitize` skill. A model cannot apply a regex
list or compute Shannon entropy the same way twice, and this check must give the same
answer every time, so the skill calls this script instead of scanning by hand.

Usage:
  pr_sanitize.py --context pr_body < text            # scan stdin
  pr_sanitize.py --context pr_body --input FILE      # scan a file
  pr_sanitize.py ... --patterns PATH                 # override the policy file
  pr_sanitize.py ... --log-dir DIR                   # append one line to DIR/pr-sanitize.log

Output: one JSON object on stdout (the contract in skills/pr-sanitize/SKILL.md section 2).
Exit code: 0 when the text may be published (CLEAN or REDACTED), 1 when BLOCKED,
2 on a usage error. Matched values never appear in the output or the log.
"""

from __future__ import annotations

import argparse
import datetime
import enum
import json
import math
import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

__all__ = ["Policy", "ScanResult", "load_policy", "scan"]

PATTERNS_ENV = "PATTERNS_PATH"
PATTERNS_FILE = "patterns.json"
LOG_FILE = "pr-sanitize.log"
DEFAULT_REPLACEMENT = "[REDACTED:{pattern_id}]"
# Same ceiling as patterns.json config.max_scan_size_bytes; used when the policy omits it.
DEFAULT_MAX_SCAN_BYTES = 1024 * 1024
# Tokens for the entropy detector are split on whitespace and the punctuation that
# usually surrounds a value (quotes, brackets, separators), so "key=VALUE" yields VALUE.
TOKEN_SPLIT = re.compile(r"[\s\"'`,;:()\[\]{}<>=]+")

EXIT_PUBLISHABLE = 0
EXIT_BLOCKED = 1
EXIT_USAGE = 2

_PLUGIN_ROOT = Path(__file__).resolve().parent.parent


class Action(enum.Enum):
    """What a pattern match does to the text."""

    BLOCK = "block"
    REDACT = "redact"
    WARN = "warn"


class Verdict(enum.Enum):
    """Overall scan outcome."""

    CLEAN = "CLEAN"
    REDACTED = "REDACTED"
    BLOCKED = "BLOCKED"


class PolicyError(Exception):
    """The policy file is missing or cannot be used. Carries the block reason id."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class RegexDetector:
    """A compiled regex pattern."""

    pattern_id: str
    action: Action
    regex: re.Pattern[str]


@dataclass(frozen=True, slots=True)
class EntropyDetector:
    """Flags high-entropy tokens whose length is within [min_length, max_length]."""

    pattern_id: str
    action: Action
    threshold: float
    min_length: int
    max_length: int
    excludes: tuple[re.Pattern[str], ...]


Detector = RegexDetector | EntropyDetector


@dataclass(frozen=True, slots=True)
class Policy:
    """Detectors loaded from patterns.json, plus patterns that failed to compile."""

    detectors: tuple[Detector, ...]
    replacement: str
    max_scan_bytes: int
    compile_failures: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Match:
    """One detector hit as a half-open character range."""

    start: int
    end: int
    pattern_id: str
    action: Action


@dataclass(frozen=True, slots=True)
class ScanResult:
    """The JSON contract returned to the caller."""

    verdict: Verdict
    text: str
    redacted_patterns: tuple[str, ...] = ()
    blocked_patterns: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    redacted_count: int = 0

    @property
    def ok(self) -> bool:
        """True when the text may be published as returned."""
        return self.verdict is not Verdict.BLOCKED

    def to_json(self) -> dict[str, object]:
        """Return the contract fields as a JSON-ready dict."""
        return {
            "ok": self.ok,
            "text": self.text,
            "scan_result": self.verdict.value,
            "redacted_count": self.redacted_count,
            "redacted_patterns": list(self.redacted_patterns),
            "blocked_patterns": list(self.blocked_patterns),
            "warnings": list(self.warnings),
        }


def blocked(reason: str) -> ScanResult:
    """Return a BLOCKED result that never carries the original text."""
    return ScanResult(verdict=Verdict.BLOCKED, text="", blocked_patterns=(reason,))


def find_patterns_file(explicit: Path | None, repo_root: Path | None) -> Path | None:
    """Return the first policy file that exists, in the order the skill documents."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    env = os.environ.get(PATTERNS_ENV)
    if env:
        candidates.append(Path(env))
    candidates.append(_PLUGIN_ROOT / PATTERNS_FILE)
    if repo_root is not None:
        candidates.append(repo_root / "packages" / "sensitive-guard" / PATTERNS_FILE)
    candidates.append(_PLUGIN_ROOT.parent.parent / "packages" / "sensitive-guard" / PATTERNS_FILE)
    return next((c for c in candidates if c.is_file()), None)


def _parse_action(raw: object) -> Action:
    try:
        return Action(raw)
    except ValueError as err:
        raise PolicyError("patterns_file_invalid") from err


def _build_detector(entry: dict[str, object]) -> Detector:
    pattern_id = str(entry["id"])
    action = _parse_action(entry.get("action"))
    if entry.get("type", "regex") == "entropy":
        excludes = tuple(re.compile(str(x)) for x in _as_list(entry.get("exclude_patterns")))
        return EntropyDetector(
            pattern_id=pattern_id,
            action=action,
            threshold=float(str(entry["threshold"])),
            min_length=int(str(entry["min_length"])),
            max_length=int(str(entry["max_length"])),
            excludes=excludes,
        )
    return RegexDetector(pattern_id=pattern_id, action=action, regex=re.compile(str(entry["regex"])))


def _as_list(value: object) -> list[object]:
    return list(value) if isinstance(value, list) else []


def load_policy(path: Path) -> Policy:
    """Load and compile patterns.json.

    Raises:
        PolicyError: with reason ``patterns_file_invalid`` when the file is not valid JSON
            or an entry lacks a required key or names an unknown action.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data["patterns"]
        config = data.get("config", {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        raise PolicyError("patterns_file_invalid") from err
    if not isinstance(entries, list):
        raise PolicyError("patterns_file_invalid")

    detectors: list[Detector] = []
    failures: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict) or "id" not in entry:
            raise PolicyError("patterns_file_invalid")
        try:
            detectors.append(_build_detector(entry))
        except re.error:
            # One bad regex must not disable the rest of the policy (skill section 5).
            failures.append(str(entry["id"]))
        except (KeyError, ValueError) as err:
            raise PolicyError("patterns_file_invalid") from err
    return Policy(
        detectors=tuple(detectors),
        replacement=str(config.get("redact_replacement", DEFAULT_REPLACEMENT)),
        max_scan_bytes=int(config.get("max_scan_size_bytes", DEFAULT_MAX_SCAN_BYTES)),
        compile_failures=tuple(failures),
    )


def shannon_entropy(token: str) -> float:
    """Return the Shannon entropy of ``token`` in bits per character."""
    if not token:
        return 0.0
    length = len(token)
    return -sum((n / length) * math.log2(n / length) for n in Counter(token).values())


def _entropy_matches(text: str, det: EntropyDetector) -> list[Match]:
    matches: list[Match] = []
    pos = 0
    for token in TOKEN_SPLIT.split(text):
        if not token:
            continue
        start = text.index(token, pos)
        pos = start + len(token)
        if not det.min_length <= len(token) <= det.max_length:
            continue
        if any(x.search(token) for x in det.excludes):
            continue
        if shannon_entropy(token) >= det.threshold:
            matches.append(Match(start, pos, det.pattern_id, det.action))
    return matches


def find_matches(text: str, detectors: Sequence[Detector]) -> list[Match]:
    """Return every detector hit in ``text``."""
    matches: list[Match] = []
    for det in detectors:
        if isinstance(det, EntropyDetector):
            matches.extend(_entropy_matches(text, det))
            continue
        matches.extend(
            Match(m.start(), m.end(), det.pattern_id, det.action)
            for m in det.regex.finditer(text)
            if m.end() > m.start()
        )
    return matches


def merge_ranges(matches: Sequence[Match]) -> list[Match]:
    """Merge overlapping redaction ranges so no fragment of a secret survives.

    The outer (earliest-starting, then longest) range keeps its pattern id; a range that
    only partly overlaps extends it rather than leaving its tail in clear text.
    """
    merged: list[Match] = []
    for m in sorted(matches, key=lambda x: (x.start, -x.end)):
        if merged and m.start < merged[-1].end:
            last = merged[-1]
            merged[-1] = Match(last.start, max(last.end, m.end), last.pattern_id, last.action)
            continue
        merged.append(m)
    return merged


def _unique(ids: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ids))


def scan(text: str, policy: Policy) -> ScanResult:
    """Classify ``text`` against ``policy`` (skill section 3.3)."""
    warnings = [f"warn:regex_compile_failed:{pid}" for pid in policy.compile_failures]
    if not text:
        return ScanResult(verdict=Verdict.CLEAN, text="", warnings=tuple(warnings))
    if len(text.encode("utf-8")) > policy.max_scan_bytes:
        return blocked("payload_too_large")

    matches = find_matches(text, policy.detectors)
    by_action: dict[Action, list[Match]] = {a: [] for a in Action}
    for m in matches:
        by_action[m.action].append(m)
    warnings += [f"warn:{pid}" for pid in _unique([m.pattern_id for m in by_action[Action.WARN]])]

    if by_action[Action.BLOCK]:
        return ScanResult(
            verdict=Verdict.BLOCKED,
            text="",
            blocked_patterns=_unique([m.pattern_id for m in by_action[Action.BLOCK]]),
            warnings=tuple(warnings),
        )
    if not by_action[Action.REDACT]:
        return ScanResult(verdict=Verdict.CLEAN, text=text, warnings=tuple(warnings))

    ranges = merge_ranges(by_action[Action.REDACT])
    out: list[str] = []
    cursor = 0
    for r in ranges:
        out.append(text[cursor : r.start])
        out.append(policy.replacement.replace("{pattern_id}", r.pattern_id))
        cursor = r.end
    out.append(text[cursor:])
    return ScanResult(
        verdict=Verdict.REDACTED,
        text="".join(out),
        redacted_patterns=_unique([m.pattern_id for m in by_action[Action.REDACT]]),
        warnings=tuple(warnings),
        redacted_count=len(ranges),
    )


def log_line(result: ScanResult, context: str, now: datetime.datetime) -> str:
    """Return the one-line log record. It names pattern ids only, never matched values."""
    return (
        f"{now.isoformat()} ctx={context} result={result.verdict.value} "
        f"redacted={result.redacted_count} blocked={len(result.blocked_patterns)} "
        f"patterns_redacted={','.join(result.redacted_patterns)} "
        f"patterns_blocked={','.join(result.blocked_patterns)}\n"
    )


def run(
    text: str,
    context: str,
    patterns: Path | None,
    log_dir: Path | None,
    clock: Callable[[], datetime.datetime],
) -> ScanResult:
    """Locate the policy, scan, and optionally log. Policy problems block publication."""
    path = find_patterns_file(patterns, Path.cwd())
    if path is None:
        result = blocked("patterns_file_missing")
    else:
        try:
            result = scan(text, load_policy(path))
        except PolicyError as err:
            result = blocked(err.reason)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        with (log_dir / LOG_FILE).open("a", encoding="utf-8") as fh:
            fh.write(log_line(result, context, clock()))
    return result


def _utc_now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--context", required=True, help="label for the log, e.g. pr_body")
    parser.add_argument("--input", type=Path, help="file to scan (default: stdin)")
    parser.add_argument("--patterns", type=Path, help="policy file (default: search order in the skill)")
    parser.add_argument("--log-dir", type=Path, help="append one line to DIR/pr-sanitize.log")
    args = parser.parse_args(argv)

    try:
        text = args.input.read_text(encoding="utf-8") if args.input else sys.stdin.read()
    except (OSError, UnicodeDecodeError) as err:
        sys.stderr.write(f"pr_sanitize: cannot read input: {err}\n")
        return EXIT_USAGE

    result = run(text, args.context, args.patterns, args.log_dir, _utc_now)
    sys.stdout.write(json.dumps(result.to_json(), ensure_ascii=False) + "\n")
    return EXIT_PUBLISHABLE if result.ok else EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
