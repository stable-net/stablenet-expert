---
description: Give it a symptom and it finds the root cause, reports it, and stops — touching neither code nor a PR.
argument-hint: "\"<what goes wrong, and how>\"  [--path <file/directory to narrow to>]"
---

# /core-dev:diagnose

Take a symptom and report **only what the root cause is**. Unlike
`/core-dev:work-with-prompt` it does **not** carry on into design, implementation, tests or a PR
— this is **read-only diagnosis**.

Internally it dispatches the `diagnoser` agent, which retrieves evidence from
stablenet-knowledge, applies root-cause-lifecycle, and produces `diagnosis.md`. It keeps no
reproduction test, modifies no code, creates no branch, and does not advance to PLANNING.

> When to use it: to work out "why is this happening?" quickly. To have the fix carried out
> autonomously as well, use `/core-dev:work-with-prompt` instead.

---

## 0. Argument shape
- Basic: `/core-dev:diagnose "some transactions are wrongly rejected right after an epoch change"`
- Scope hint (optional): `... --path core/txpool` — the path the diagnoser looks at first (without
  it, stablenet-knowledge searches broadly).

---

## 1. Validate the argument
```
1.1. The quoted body -> problem_text. Option --path <path> -> focus_path (optional).
1.2. Empty body -> print usage and stop:
     "usage: /core-dev:diagnose \"<symptom / problem description>\" [--path <path>]"
```

## 2. Job directory (diagnoses are kept apart from tickets)
```
2.1. bash: git rev-parse --show-toplevel -> repo_root (on failure stop: "run inside a git repo")
2.2. bash: date -u +"%Y%m%d_%H%M%S" -> timestamp
2.3. workspace = "{repo_root}/.stablenet-expert/diagnoses/DIAG-{timestamp}"
2.4. bash: mkdir -p {workspace}
2.5. Auto-redact local secrets: replace obvious secrets in problem_text
     (sk-/ghp_/-----BEGIN/tokens/passwords) with "[REDACTED]" (never a hard stop).
```

## 3. Dispatch the diagnoser
The agent's own document holds the procedure and the diagnosis.md format. Pass values only.
```
3.1. Agent(
       subagent_type="diagnoser",
       description="Diagnose root cause for DIAG-{timestamp}",
       prompt=
         "workspace_dir={workspace}\n"
         "repo_root={repo_root}\n"
         "problem: {problem_text}\n"
         "focus_path: {focus_path or '(none)'}"
     )
```

## 4. Report the result
```
4.1. Read {workspace}/diagnosis.md and summarize for the user:
     - the root cause in one line
     - two or three key pieces of evidence (file:line)
     - confidence
     - "full diagnosis: {workspace}/diagnosis.md"
4.2. Note: "To carry on into the fix: /core-dev:work-with-prompt \"{problem_text}\""
```

## 5. Done when (checklist)
- [ ] An empty body prints usage
- [ ] A clear error outside a git repository
- [ ] A DIAG-{timestamp} diagnosis directory created (separate from tickets)
- [ ] The diagnoser produces diagnosis.md (no code, branch or PR changes)
- [ ] Root cause, evidence and confidence summarized
