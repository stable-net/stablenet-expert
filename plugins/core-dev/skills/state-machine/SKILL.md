---
name: state-machine
description: "Pipeline state for core-dev: the state.json data model, the gate each transition must pass, failure logging and resume points, applied through scripts/state_machine.py. Use whenever an agent or command creates, reads or advances a ticket's state.json, records a failure, or resumes an interrupted run."
type: skill
metadata:
  layer: tool
  stage: record
---

# State Machine

core-dev 파이프라인의 상태 전이를 관리한다. state.json 쓰기는 `scripts/state_machine.py`가 하고(2.1~2.5),
이 문서는 데이터 모델과 게이트, 재개 지점 판단(2.6)을 정한다.

---

## 1. 데이터 모델

### state.json 스키마

```jsonc
{
  "ticket_id": "STABLE-1234",
  "created_at": "2026-05-28T00:00:00Z",
  "workspace_dir": ".stablenet-expert/tickets/STABLE-1234_20260528_000000",
  "ticket_type": "feature",
  "pipeline_variant": "full",
  "requirement_source": "jira",   // "jira" (default) | "local" (free-text work-with-prompt entry)

  "current_state": "TICKET_INTAKE",
  "current_agent": null,

  "states": {
    "TICKET_INTAKE": { "status": "pending", "started_at": null, "completed_at": null, "artifacts": [], "sensitive_check": null },
    "ANALYSIS":      { "status": "pending", "started_at": null, "completed_at": null, "artifacts": [], "reproduction_confirmed": false },
    "PLANNING":      { "status": "pending", "started_at": null, "completed_at": null, "artifacts": [] },
    "DESIGN":        { "status": "pending", "started_at": null, "completed_at": null, "artifacts": [], "revision": 0 },
    "IMPLEMENTATION":{ "status": "pending", "started_at": null, "completed_at": null, "branch": null, "plan_progress": null, "commits": [], "reproduction_commit": null },
    "EVALUATION":    { "status": "pending", "started_at": null, "completed_at": null, "results": { "unit_test": null, "lint": null, "security": null, "chainbench": null }, "report_path": null, "cycle": 1, "failure_doc": null },
    "COMPLETION":    { "status": "pending", "pr_url": null, "merged_at": null, "merge_commit": null }
  },

  "block_reason": null,        // BLOCKED 전이 시 --reason 값 (2.3). blocked_from 은 직전 상태
  "blocked_from": null,

  "failure_log": [],
  "failure_summary": { "total_failures": 0, "by_state": {}, "by_type": {}, "recurring_patterns": [] },

  "config": {
    "max_design_revisions": 3,
    "max_eval_cycles": 3,
    "base_ref": null,            // intake 시점 `git rev-parse HEAD` — 이 티켓의 베이스 커밋(불변).
                                 // implementer 는 여기서 분기한다. 다른 브랜치 checkout/pull 로
                                 // 베이스를 옮기지 않는다 (implementer §3.1).
    "base_policy": "current",    // "current" (default: 현재 HEAD 가 베이스) | "latest" (opt-in:
                                 // 원격 기본 브랜치 최신에서 분기 — origin/HEAD 해석, main 가정 금지)
    "autonomy": {
      "mode": "interactive",     // "interactive" (default) | "auto"
      "on_blocked": "halt",      // "halt" (default) | "escalate" — what to do at BLOCKED/limits
      "auto_merge": false        // false → PR 생성까지만 자율, merge/push/tag 는 게이트 유지(권장)
    }
  }
}
```

### reproduce-first / bug-cycle 필드 (item 10)

- `states.ANALYSIS.reproduction_confirmed` (bool) — analyzer가 재현 테스트를 RED로 확인하면 true.
- `states.IMPLEMENTATION.reproduction_commit` (sha) — implementer가 재현 테스트를 올린 첫 커밋(red).
- `states.EVALUATION.cycle` (int, 1부터) — **bug-cycle 카운트의 단일 소스.** orchestrator §5가
  EVALUATION_FAIL→bug-cycle 진입 시 +1 한다. analyzer(`analysis-revisited-{N}`)·planner(`plan-fix-{N}`)·
  evaluator(`test-report-{N}`)는 파일 개수를 세지 말고 **이 값을 {N}으로 읽는다.** failure_log의
  state=="EVALUATION" 개수와 일치해야 한다(교차검증).
- `states.EVALUATION.failure_doc` (path) — FAIL 시 그 사이클의 `test-report-{N}.md`. orchestrator가
  analyzer 재진입에 전달.
- 실패유형 `reproduction_unobtainable` — analyzer가 증상을 재현하는 테스트를 만들지 못할 때. ANALYSIS
  단계 실패 → autonomy 1회 escalate 후 **BLOCKED**(정답 오라클이 없으면 red→green을 닫을 수 없으므로 진행 불가).

### plan_progress 스키마 (IMPLEMENTATION 상태)

```jsonc
{
  "total_steps": 5,
  "steps": [
    {
      "step_id": 1,
      "description": "...",
      "status": "completed",
      "commits": ["a1b2c3d"],
      "started_at": "...",
      "completed_at": "...",
      "last_checkpoint": null
    }
  ]
}
```

### last_checkpoint 스키마

```jsonc
{
  "at": "2026-05-28T01:45:00Z",
  "reason": "token_limit",
  "work_in_progress": "함수 구현 70%. edge case 처리 남음",
  "uncommitted_files": ["consensus/wbft/finalize.go"]
}
```

### failure_entry 스키마

```jsonc
{
  "id": "fail-001",
  "occurred_at": "2026-05-28T01:23:45Z",
  "state": "EVALUATION",
  "agent": "evaluator",
  "step": "unit_test",
  "attempted_action": {
    "description": "...",
    "command": "go test ./consensus/wbft/...",
    "related_plan_step": "plan.md#step-3",
    "related_design": "design-v2.md#section-2.1",
    "modified_files": ["..."]
  },
  "expected_outcome": "TestFinalize PASS",
  "actual_outcome": {
    "type": "test_failure",   // test_failure | build_error | evaluation_failure | security_fail | reproduction_unobtainable | ...
    "summary": "panic: nil pointer",
    "details": "...",
    "exit_code": 2,
    "log_file": "logs/eval-fail-001.log"
  },
  "agent_analysis": {
    "root_cause_hypothesis": "...",
    "confidence": "mid",
    "suggested_fix": "..."
  },
  "resolution": {
    "action": "retry_cycle",
    "transitioned_to": "ANALYSIS",
    "retry_count": 1
  }
}
```

---

## 2. 제공 함수

2.1~2.5는 스크립트가 실행한다. state.json을 `Write`/`Edit`으로 직접 고치지 않는다.
모든 에이전트가 이 파일을 보고 다음 행동을 정하므로, 쓰기는 매번 같아야 하고 반쯤 쓰인 파일이
남으면 안 된다. 스크립트는 임시 파일에 쓴 뒤 이름을 바꿔 원자적으로 저장한다.

```bash
SM="python3 ${CLAUDE_PLUGIN_ROOT}/scripts/state_machine.py"
```

- **필요한 것**: `python3` 3.11 이상, `git`. 표준 라이브러리만 쓴다.
- **출력**: stdout에 JSON 객체 하나.
- **종료 코드**: `0` 성공, `1` 전이 거부(`TRANSITION_BLOCKED`, `STATE_MISMATCH`, `STEP_NOT_FOUND`,
  `STATE_EXISTS`), `2` 인자 오류 또는 state.json을 읽을 수 없음(`STATE_INVALID`).
- **거부되면 파일은 바뀌지 않는다.** 출력의 `missing`을 채우고 같은 명령을 다시 실행한다.
- **스크립트를 실행할 수 없으면**(`python3` 없음, 파일 없음) 손으로 state.json을 고치지 말고
  BLOCKED 사유로 사용자에게 보고한다.

이 문서 밖(에이전트·커맨드)의 `transition(workspace_dir, from, to, artifacts)` 같은 표기는 아래
명령을 뜻한다. 이 스크립트가 다루지 않는 필드(`current_agent`, `states.COMPLETION.pr_url`,
`states.EVALUATION.cycle += 1`, `states.EVALUATION.results` 등)는 지금처럼 소유 에이전트가 쓴다.

### 2.1 init_state

```bash
$SM init --workspace {workspace_dir} --ticket-id {ticket_id} --ticket-type {feature|bugfix|code_review|release} \
  --variant {full|review_only|release} [--requirement-source jira|local] [--base-ref {sha}] [--base-policy current|latest]
```

- 1장의 스키마로 state.json을 만든다. 모든 `states[*].status`는 `"pending"`, `current_state`는 `TICKET_INTAKE`.
- `config.autonomy`는 `requirement_source`에서 정한다. `local`이면 `auto`/`escalate`, `jira`이면
  `interactive`/`halt`. `auto_merge`는 항상 `false`다(merge·push·tag는 별도 게이트).
- `--base-ref`를 주지 않으면 현재 디렉터리에서 `git rev-parse HEAD`로 채운다.
- 이미 state.json이 있으면 덮어쓰지 않고 `STATE_EXISTS`로 거부한다.

### 2.2 get_current_state

```bash
$SM show --workspace {workspace_dir}
```

`ticket_id`, `current_state`, `current_agent`, 현재 상태 레코드, `failure_summary`를 돌려준다.
IMPLEMENTATION이면 `plan_progress` 요약(총 step 수, 완료 수, 현재 step 설명)을 더한다.

### 2.3 transition

```bash
$SM transition --workspace {workspace_dir} --from {STATE} --to {STATE} [--artifact {path} ...] \
  [--reason {text}] [--repo-root {target repo}]
```

`current_state`가 `--from`과 다르면 `STATE_MISMATCH`. 같으면 아래 게이트를 검사한다.
게이트를 통과하면 `--from` 레코드를 `completed`로, `--to` 레코드를 `in_progress`로 바꾸고 시각과
아티팩트(중복 제거)를 기록한다.

| From → To | 게이트 |
|---|---|
| TICKET_INTAKE → ANALYSIS | `ticket.json` 존재. `sensitive_check.result`가 `"BLOCKED"`이면 거부 |
| ANALYSIS → PLANNING | `analysis.md`가 200자 초과. `related-code.json`의 `pack`/`ckv`/`ckg`/`impacts` 중 하나 이상이 비어 있지 않음. **bugfix**는 추가로 재현 게이트 |
| PLANNING → DESIGN | `plan.md`에 `## Step` 헤더가 1개 이상 |
| DESIGN → IMPLEMENTATION | `design-v*.md`가 1개 이상. `states.DESIGN.revision` ≤ `max_design_revisions` |
| IMPLEMENTATION → EVALUATION | 모든 step이 `completed`이고 커밋이 있음. 대상 저장소에 커밋하지 않은 변경이 없음 |
| EVALUATION → COMPLETION | `states.EVALUATION.results`의 모든 값이 `PASS` 또는 `WARN` (`null`도 거부) |
| EVALUATION → ANALYSIS | 결과 중 `FAIL`이 하나 이상. `states.EVALUATION.cycle` < `max_eval_cycles` |
| 아무 상태 → BLOCKED | `--reason` 필수. `state.block_reason`과 `state.blocked_from`에 기록 |

- **재현 게이트 (bugfix, HARD)**: `reproduction.json`이 있고, `states.ANALYSIS.reproduction_confirmed`,
  `red_confirmed`, `symptom_red_confirmed`가 모두 `true`이고, `symptom_assertion`이 비어 있지 않아야
  한다. 인접한 다른 assertion만 실패하고 증상 assertion은 GREEN인 경우(`reproduction_inadequate`)를
  막는 지점이다. 정당하게 재현할 수 없으면 analyzer가 `reproduction_unobtainable`을 사유로 BLOCKED로
  전이한다. 이 게이트를 우회하는 다른 경로는 없다.
- **sensitive_check가 차단 목록인 이유**: 이 게이트가 막아야 하는 것은 *치명적 민감정보가 탐지된
  티켓*이지 *스캔하지 않은 티켓*이 아니다. 허용 목록이면 진입점이 새 결과값을 쓸 때마다 파이프라인이
  조용히 멈춘다. jira-gateway 폐기로 `"NOT_SCANNED"`가 생겼을 때 실제로 정상 경로가 막혔다.
- **related-code.json 키**: 구 스키마의 `results` 배열은 analyzer가 더 이상 쓰지 않는다. 없는 키를
  검사하면 게이트가 무력해진다.
- **uncommitted 검사**: 대상 저장소는 `--repo-root`, 없으면 workspace에서 `git rev-parse --show-toplevel`로
  찾는다. workspace 경로 자체(state.json이 있는 곳)는 검사에서 뺀다.
- **cycle 교차검증**: `failure_log`의 `state=="EVALUATION"` 항목 수가 `cycle`과 다르면 거부하지 않고
  `warnings`에 남긴다. bug-cycle 진입 시 `cycle += 1`은 orchestrator §5가 이 전이 직후에 한다.
- **BLOCKED에 한도 조건을 걸지 않는 이유**: 반복 한도 초과(`cycle` ≥ `max_eval_cycles`, revision 초과)는
  BLOCKED로 가는 여러 길 중 하나다. 재현 불가, 검색 서버 장애처럼 다른 길도 있다. 어느 길이든 사유는
  반드시 남겨야 하므로 사유를 필수로 받는다.

거부 출력 예:

```jsonc
{ "error": "TRANSITION_BLOCKED", "missing": ["analysis.md not found"], "warnings": [], "from": "ANALYSIS", "to": "PLANNING" }
```

### 2.4 update_step_progress

```bash
$SM update-step --workspace {workspace_dir} --step-id {N} --status {pending|in_progress|completed|failed} \
  [--checkpoint '{json}' | --clear-checkpoint] [--commit {sha} ...]
```

- `in_progress`이고 `started_at`이 비어 있으면 지금 시각을 넣는다.
- `completed`이면 `completed_at`을 넣고 `last_checkpoint`를 지운다.
- `--commit`은 그 step과 `states.IMPLEMENTATION.commits` 양쪽에 중복 없이 더한다.
- step이 없으면 `STEP_NOT_FOUND`.

### 2.5 log_failure

```bash
$SM log-failure --workspace {workspace_dir} --entry '{failure_entry json}'
```

- `id`가 없으면 `fail-{3자리 순번}`, `occurred_at`이 없으면 지금 시각을 넣는다.
- `failure_summary.total_failures`, `by_state`, `by_type`을 갱신한다.
- `recurring_patterns`: `actual_outcome.summary`를 키로 정규화한다. 소문자로 바꾸고, 숫자·16진수·줄
  번호를 지우고, 첫 내용어 세 개와 첫 파일 경로를 남긴다
  (`"nil pointer in consensus/wbft.go:123"` → `"nil_pointer:consensus/wbft.go"`).
  같은 키가 이미 있으면 `occurrences`와 `failure_ids`를 늘리고, 없으면 같은 키가 2건 이상일 때 새로 만든다.

---

### 2.6 get_resume_point(workspace_dir)

**역할**: 중단된 작업의 재개 지점을 반환. 아티팩트가 "부분 완성"인지 판단해야 하므로 스크립트가 아니라
모델이 한다. state.json은 읽기만 한다(`$SM show`로 읽어도 된다). BLOCKED의 `block_reason`은
2.3이 기록한 `state.block_reason`이다.

**입력**:
- `workspace_dir` (string)

**절차**:

1. `Read` 도구로 state.json 로드.

2. **상태별 재개 지점 결정**:

   **current_state == "IMPLEMENTATION"** (가장 정교한 복구):
   - `plan_progress.steps` 에서 첫 번째 non-completed step 탐색
   - 해당 step의 last_checkpoint 존재 시:
     ```jsonc
     {
       "state": "IMPLEMENTATION",
       "step": { "step_id": N, "description": "...", "status": "in_progress" },
       "checkpoint": { "at": "...", "reason": "...", "work_in_progress": "...", "uncommitted_files": [...] }
     }
     ```
   - checkpoint 없이 in_progress인 step:
     - `Bash`: `cd {repo_root} && git diff --name-only` 로 uncommitted 파일 확인
     - 결과를 checkpoint 형태로 구성하여 반환

   **current_state == "ANALYSIS" / "PLANNING" / "DESIGN"** (중단된 단계 복구):
   - 해당 단계의 아티팩트 존재 여부 확인:
     - ANALYSIS: analysis.md 또는 related-code.json 부분 존재 시 → "partial" 표시
     - PLANNING: plan.md 부분 존재 시 → "partial"
     - DESIGN: design-v{N}.md 가 있지만 design-changelog.md 가 없는 경우 → "review_pending"
   - 반환:
     ```jsonc
     {
       "state": "<current_state>",
       "sub_status": "fresh" | "partial" | "review_pending",
       "existing_artifacts": [...],
       "recommendation": "처음부터 재실행" | "기존 아티팩트 활용하여 이어서"
     }
     ```

   **current_state == "EVALUATION"**:
   - 마지막 test-report.md 존재 여부 확인
   - 진행 중이던 stage(unit_test/lint/security/chainbench) 식별
   - 반환:
     ```jsonc
     { "state": "EVALUATION", "last_stage_completed": "lint", "next_stage": "security" }
     ```

   **current_state == "TICKET_INTAKE" / "COMPLETION"**:
   - 단순 반환: `{ "state": current_state, "step": null, "checkpoint": null }`

   **current_state == "BLOCKED"**:
   - 반환:
     ```jsonc
     {
       "state": "BLOCKED",
       "block_reason": "...",
       "failure_summary": {...},
       "recommendation": "유저 개입 필요"
     }
     ```

**출력**: 위의 상태별 재개 지점 객체.

---

## 3. 전이 규칙 요약표

2.3의 게이트 표가 정본이다. 스크립트(`scripts/state_machine.py`)와 그 테스트
(`scripts/tests/test_state_machine.py`)가 이 표를 고정한다. 게이트를 바꿀 때는 셋을 함께 고친다.

---

## 4. 사용 예시

### 새 작업 시작
```bash
$SM init --workspace .stablenet-expert/tickets/STABLE-1234_20260528_120000 --ticket-id STABLE-1234 \
  --ticket-type feature --variant full
# ticket.json 작성
$SM transition --workspace .stablenet-expert/tickets/STABLE-1234_20260528_120000 \
  --from TICKET_INTAKE --to ANALYSIS --artifact ticket.json
```

### Implementation 중단 후 복구
```
1. get_resume_point(workspace_dir)  (2.6)
   → { state: "IMPLEMENTATION", step: {step_id: 2, ...}, checkpoint: {...} }
2. checkpoint.work_in_progress 를 Implementer agent 에 전달하여 재개
3. step 완료 시: $SM update-step --workspace {ws} --step-id 2 --status completed --commit e4f5g6h
```

### 실패 기록
```bash
$SM log-failure --workspace {ws} --entry '{"state":"EVALUATION","agent":"evaluator","step":"unit_test",
  "actual_outcome":{"type":"test_failure","summary":"..."},
  "resolution":{"action":"retry_cycle","transitioned_to":"ANALYSIS","retry_count":1}}'
$SM transition --workspace {ws} --from EVALUATION --to ANALYSIS
```

### 한도 초과로 중단
```bash
$SM transition --workspace {ws} --from EVALUATION --to BLOCKED --reason "max_eval_cycles (3) exceeded"
```
