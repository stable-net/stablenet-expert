---
name: pr-sanitize
description: "Scrubs sensitive values from text before it is published: PR titles and bodies, squash commit bodies, PR review replies and Jira comments. Runs a deterministic scanner over packages/sensitive-guard/patterns.json and returns sanitized text or a block. Use right before any gh or Jira call that publishes text."
type: skill
metadata:
  layer: step
  stage: verify
  weight: sanity
---

# PR Sanitize

Scrub any string that will be published externally (PR body, squash commit
body, Jira comment) before it leaves the local machine.

This skill exists because Phase 1's sensitive-filter MCP servers protect
*incoming* data (Jira → LLM, code → LLM). Phase 7 needs the same protection
on *outgoing* data (LLM → GitHub, LLM → Jira).

The scan is done by a script, not by reading the patterns and matching by hand. The same
text must get the same verdict every time, and entropy scoring cannot be done reliably
by eye.

---

## 1. Inputs

- `text`: the string to be published.
- `context`: short label, used only in logs and warnings. E.g.
  `"pr_body"`, `"squash_commit_body"`, `"jira_comment"`.

## 2. Outputs

```jsonc
{
  "ok": true | false,
  "text": "<sanitized string>",
  "scan_result": "CLEAN" | "REDACTED" | "BLOCKED",
  "redacted_count": N,
  "redacted_patterns": ["..."],   // pattern IDs only, never the matched values
  "blocked_patterns": ["..."],
  "warnings": ["..."]
}
```

- `ok = true` when the text is safe to publish as `text`.
- `ok = false` when `scan_result == "BLOCKED"` — the caller must abort and
  surface the problem to the user.

---

## 3. Procedure

`pr-sanitize.scan(text, context)` in the agent and command documents means these steps.

- [ ] **1. Write the text to a file.** Use `{workspace_dir}/logs/sanitize-{context}.txt`, or a
  file under `$TMPDIR` when there is no workspace. Passing the text through a file keeps
  quoting and newlines intact; do not pipe it through `echo`.
- [ ] **2. Run the scanner.** Requires `python3` 3.11 or later and nothing else (standard
  library only).

  ```bash
  python3 ${CLAUDE_PLUGIN_ROOT}/scripts/pr_sanitize.py \
    --context {context} --input {file} [--log-dir {workspace_dir}/logs]
  ```

  stdout is the JSON in section 2. Exit code 0 means publishable (CLEAN or REDACTED),
  1 means BLOCKED, 2 means the input file could not be read: fix the path and run again.
- [ ] **3. Publish only the returned `text`.** Never the original, and never text you edited
  after the scan. If you change the text, go back to step 1.
- [ ] **4. Delete the input file** once the call that publishes it has returned.

The scanner finds the policy file in this order: `--patterns`, the `PATTERNS_PATH`
environment variable, `${CLAUDE_PLUGIN_ROOT}/patterns.json` (the copy bundled with
marketplace installs), then `packages/sensitive-guard/patterns.json` in the source tree.
With `--log-dir` it appends one line per scan to `pr-sanitize.log`, naming pattern ids and
counts only, never matched values. Overlapping redactions are merged so that no fragment
of a value survives; the outermost range keeps its pattern id.

---

## 4. Caller obligations

The caller (Orchestrator §4 PR creation, /merge §3 squash body, /work review
cycle) must:

1. Pass the entire string in one call. Do not concatenate then publish
   without re-scanning.
2. On `ok = false`, immediately stop the publishing action and report to
   the user. Suggested message:
   > Sensitive content detected in {context}; cannot publish. Detected patterns: {blocked_patterns}.
   > Edit the source artifact (analysis.md, plan.md, design-v*.md) to remove the
   > value, then re-run the step.
3. On `scan_result = "REDACTED"`, prefer:
   - Going back to the source artifact and removing the value at its origin,
     so the redaction markers don't leak into git history.
   - Falling back to publishing the sanitized text only when the user
     confirms.
4. If the script cannot run at all (no `python3`, script missing), treat it as BLOCKED
   with reason `scanner_unavailable`. Do not fall back to scanning by hand.

---

## 5. Failure modes

| Condition | Behavior |
|-----------|----------|
| patterns.json missing | BLOCKED with `patterns_file_missing`. |
| patterns.json malformed | BLOCKED with `patterns_file_invalid`. |
| One regex fails to compile | Skip that pattern, add `warn:regex_compile_failed:{id}`, continue. |
| `text` empty | CLEAN, empty text, no warnings. |
| `text` larger than `config.max_scan_size_bytes` (1 MiB) | BLOCKED with `payload_too_large`. |

The pattern coverage and replacement format must match Phase 2's TypeScript
filter and Phase 3's Go filter. Drift between the three is a bug — fix
`packages/sensitive-guard/patterns.json` rather than tuning this skill.
The scanner's behavior is pinned by `scripts/tests/test_pr_sanitize.py`.
