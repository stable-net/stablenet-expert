---
name: reproduce-first
description: "버그수정 red→green 하네스(분석/구현/평가 공유). 재현 테스트를 먼저 만들어 *실패(RED)* 시키고(=재현 증명), 수정 후 *통과(GREEN)* 시켜 닫는다. 세 티어: simulation(go-stablenet 인-프로세스 Go 테스트) / e2e(프로젝트-빌드 바이너리로 chainbench 멀티노드, DSL 케이스 두 개: setup + symptom) / e2e_go(DSL로 표현 못 하는 프로세스 생애주기 증상만, chainbench 게이트된 Go e2e). 재현 테스트는 정답 오라클 — 한 번 작성(analyzer), 불가침(implementer), 재실행으로 검증(evaluator). reproduce_unobtainable면 조기 중단."
type: skill
metadata:
  layer: step
  stage: verify
  weight: qa
---

# Reproduce-First (red→green) — bugfix 검증 하네스

핵심 명제 (이 한 줄이 전부):
> **버그수정 = "재현 테스트가 RED(실패)였다가 GREEN(통과)이 되는 것."**
> RED를 못 보면 무엇을 고치는지 모르고, GREEN을 안 보면 고쳤는지 모른다.

> ⚠️ **재현 GREEN은 필요조건이지 충분조건이 아니다.** 재현 테스트(필수)는 "증상이 멈췄다"만
> 증명한다 — 수정이 *타당*한지(근본원인 edge를 고쳤나·형제 경로를 다 덮었나·회귀/오버핏은 없나)는
> **별개 판정**이다. 이 둘을 섞지 말 것:
> - **재현 판정(필수)** = 이 스킬의 RED→GREEN 오라클. (evaluator §4.7)
> - **수정 타당성 판정(충분)** = GREEN 위에서 추가 검증. (evaluator §4.8, analyzer §4.1 affected_sites)
> GREEN인데 타당성 FAIL이면 "버그 안 고쳐짐"이 아니라 "수정이 부당/불완전" — 재진입 안내가 다르다.

**언제**: work_type=`bugfix` 의 모든 사이클(analyzer 재현 / implementer 수정 / evaluator 검증).
**아닐 때**: 새 기능(feature)은 재현할 버그가 없다 — 일반 TDD만(implementer §TDD).

## 테스트 티어 (tier)

재현은 **증상을 가장 싸게 잡는 티어**에서 한다. 한 버그의 오라클은 **티어 하나**다.

- **tier=`simulation`** — 정적/인-프로세스 테스트. 대상 프로젝트(go-stablenet) 트리 안의
  Go 테스트(시뮬레이션 백엔드/합의 하네스). 바이너리·노드 불필요, 빠르고 결정적.
  *대부분의 버그*는 여기서 재현된다 — **simulation-first**.
- **tier=`e2e`** — 대상 프로젝트를 빌드한 **바이너리**로 chainbench가 멀티노드 망을 띄우고, 그 위에서
  chainbench **DSL 케이스**(`schemaVersion: "2"`, `kind: "case"`)를 돌려 재현한다. **합의/동기화/P2P/txpool
  전파/멀티노드 타이밍/하드포크처럼 단일 프로세스로는 재현되지 않는 증상**, 또는 simulation 티어로 재현
  실패 시 이 티어로 격상한다. 노드 멈춤·재시작·바이너리 교체도 DSL 어휘(`stopNode`·`restartNode`·`swapNode`)로
  쓴다.
- **tier=`e2e_go`** — chainbench `tests/e2e/`의 게이트된 Go 테스트(`//go:build e2e`). 증상이 DSL 어휘로
  표현되지 않는 **프로세스 생애주기 조작**을 요구할 때만 쓴다. 먼저 DSL(`swapNode` 등)로 시도하고, 표현이 안
  되는 것을 확인한 뒤에만 내려온다. 순서는 chainbench `tests/README.md`의 "먼저 DSL, 어휘로 안 되면 Go e2e"를
  따른다.

티어 선택은 analyzer §5가 한다(simulation 시도 → 못 잡거나 본질상 멀티노드면 e2e 격상 → DSL로 표현이 안
되면 e2e_go).
선택된 티어가 그 버그의 오라클이고, 세 게이트(RED/CARRY/GREEN)는 그 티어에 맞춰 동작한다.

## 재현 테스트 = 정답 오라클 (불변 규칙)

- **한 번 작성**: analyzer가 티켓의 "재현 방법" + root-cause로 **딱 하나** 만든다.
- **불가침**: implementer는 이 테스트를 **수정·삭제·약화하지 않는다**. 고쳐서 통과시키는 건
  *프로덕션 코드*이지 테스트가 아니다. (테스트를 손대 GREEN을 만드는 건 부정행위 = 거짓 GREEN.)
- **재사용**: bug 사이클이 돌아도 재생성하지 않는다. *잘못 작성된 경우에만* analyzer가 교정.
- **결정적**: 시간/난수/네트워크 의존 없이 항상 같은 결과.

## 세 게이트 (역할별)

```
RED  (analyzer §5):  티어 선택 → 재현 테스트 작성 → 실행 → 반드시 FAIL.
   simulation:        go test 작성·실행, FAIL이어야 재현 확인.
   e2e:               대상 프로젝트를 **현재(미수정) 트리**로 빌드(binary_build_cmd) →
                      01-setup.json·02-symptom.json 작성 → chainbench_validate(오프라인) 통과 →
                      chainbench_run 으로 두 케이스를 **한 suite**로 실행 →
                      setup PASS + symptom FAIL 이어야 재현 확인(symptom_red_confirmed=true).
                      setup FAIL = reproduction_inadequate(셋업 부족 — 셋업을 고친다, 갈아타지 않는다).
                      symptom PASS = 재현 안 됨.
   e2e_go:            게이트된 Go 테스트 작성 → run_cmd 실행(GSTABLE_BIN=base 빌드) → 증상 assertion FAIL.
                     재현 안 됨 → 1회 교정(또는 티어 격상) → 그래도 안 되면
                     reproduction_unobtainable → 조기 BLOCKED(autonomy: escalate 1회).
                     기록: reproduction.json{ tier, red_confirmed:true, red_output, (e2e) red{...} },
                     마커 reproduction_confirmed.

CARRY (implementer): 재현 테스트는 **불가침**(수정·삭제·약화 금지). 고치는 건 프로덕션 코드뿐.
   simulation:        그 Go 테스트를 **첫 커밋(test/red)**으로 go-stablenet 트리에 올린다(수정 전).
   e2e / e2e_go:      오라클은 *chainbench 저장소*에 산다(e2e: cases_dir 아래 두 케이스, e2e_go: test_file).
                      fix PR에 포함되지 않고, 파이프라인이 커밋하지 않으며, implementer는 절대 수정하지 않는다.
                     수정 후 로컬에서 재현 오라클을 돌려 GREEN인지 미리 확인(아니면 계속 수정).

GREEN (evaluator):   재현 오라클을 다시 실행 → 반드시 PASS(=문제 더 이상 재현 안 됨).
   simulation:        HEAD에서 go test → PASS, repro 커밋에서 → FAIL(진짜 red→green), test_file diff 비어야.
   e2e:               HEAD(수정본) 빌드로 같은 suite 실행 → setup PASS + symptom PASS;
                      parent/base 빌드로 재실행 → symptom FAIL 재확인(red_at_parent); 두 케이스 파일 미변경 확인.
   e2e_go:            HEAD 빌드로 run_cmd → PASS; parent 빌드로 → FAIL; test_file 미변경 확인.
                     PASS 못 하면 EVALUATION_FAIL: 실패문서 작성 → analyzer 재진입.
                     기록: reproduction.json{ green_confirmed, green_at_head, red_at_parent?, (e2e) green{...} }.
```

## e2e 티어: DSL 케이스 두 개 (setup + symptom)

**파일 위치** (경로·내용 어디에도 티켓 번호를 넣지 않는다 — chainbench는 공개 저장소일 수 있다.
티켓 번호는 로컬 workspace의 reproduction.json에만 둔다):

```
{CHAINBENCH_DIR}/tests/tc/go-stablenet/repro/<slug>/
  01-setup.json     # 사전조건이 갖춰졌는지 단정. base에서도 HEAD에서도 PASS
  02-symptom.json   # 티켓 증상을 단정. base에서 FAIL, HEAD에서 PASS
```

- **왜 둘로 나누나**: DSL 단계(step)에는 id 필드가 없다(`v2.schema.json`의 `expectStatement`). 반면
  `chainbench_run` 결과는 **케이스 단위**로 `{seq} {id} {status}` 줄을 낸다(chainbench
  `internal/mcp/run_tool.go:247`). 증상을 별도 케이스로 떼어야 "증상 assertion이 RED인가"를 기계로 판정할 수
  있다. 케이스가 하나면 사전조건 실패도 같은 FAIL로 보여 `reproduction_inadequate`를 가릴 수 없다.
- **같은 망**: 두 케이스는 같은 `chainPreset`(id 또는 같은 `extends`)을 쓴다. 구성이 갈리면 chainbench가
  실행 전에 거부한다(`sameComposition`).
- **구별되는 주장**(chainbench `docs/guide/dsl-authoring.md` §8): symptom 케이스는 메커니즘이 아니라 증상을
  가르는 주장을 단정한다. 예: 거부가 증상이면 `expect: "reject"`에 **`reason`을 함께** 적는다(없으면 어떤
  거절이든 통과). base에서 symptom이 FAIL하는 것이 곧 변이 검사다 — base에서 PASS하면 그 단정은 증거가 아니다.
- **커밋하지 않는다**: 두 파일은 chainbench 작업 트리에 쓰지만 파이프라인은 커밋하지 않는다. bug 사이클에서도
  재사용하고, 잘못 작성된 경우에만 analyzer가 교정한다.

**도구 호출** (전체 이름은 `mcp__plugin_core-dev_chainbench__<name>`):

| 하는 일 | 호출 |
|---|---|
| 실행 전 문법·참조 검사 | `chainbench_validate` (오프라인, 쓰기 없음) — 실패하면 실행하지 않는다 |
| 망을 띄우고 두 케이스 실행 | `chainbench_run{specs:[<01-setup.json 내용>, <02-symptom.json 내용>], suite:true, baseDir:{cases_dir}, dataDir:{workspace_dir}/chain, binary:{빌드 경로}}` |

- `spec`/`specs`는 **JSON 내용 문자열**이지 파일 경로가 아니다. 파일을 읽어 그 텍스트를 넘기고,
  `baseDir`로 preset을 찾게 한다.
- FAIL이 하나라도 있으면 `chainbench_run`은 **도구 오류**로 돌아온다. RED 실행에서는 그것이 기대한 결과다 —
  오류 텍스트의 케이스별 상태 줄로 setup/symptom을 판정하고, `session:` 줄의 경로를 `red.session`에 적는다.
- **`suite:true`는 필수다.** 없으면 두 케이스가 따로 돌아 케이스별 상태 줄이 나오지 않는다.
- **보고서는 `dataDir` 아래에 없다.** session은 chainbench 홈(또는 attach 실행이면 임시 디렉터리)에 생긴다.
  상세 보고는 출력의 `session:` 경로로 `chainbench_report{workspaceDir: <session 경로>}`를 부른다.
- **setup의 부작용은 symptom으로 이어진다.** 두 케이스는 같은 망에서 순서대로 돈다. setup이 노드를 멈추거나
  트랜잭션을 보내면 symptom은 그 상태에서 시작한다. 그것이 사전조건이면 의도대로이고, 아니면 setup은 읽기만 한다.
- **케이스 지문을 남긴다.** RED가 확정되면 두 파일의 sha256을 `cases_sha256{setup, symptom}`에 적는다.
  케이스는 chainbench 트리에 커밋되지 않은 파일이라 git diff로 수정을 볼 수 없다. evaluator가 이 값으로
  오라클이 바뀌지 않았는지 확인한다(`shasum -a 256 <file>`).

## 재현은 *티켓 증상*을 RED로 잡아야 한다 (symptom-bound RED — D-1/D-2/D-3)

RED 게이트는 "아무 assertion이나 base에서 실패"가 아니라 **"티켓이 기술한 증상을 인코딩한 바로 그
assertion이 실패"** 여야 통과다. 인접한 다른 결함이 우연히 실패해도 그건 이 티켓의 재현이 아니다.
(이게 무력하면 정답 근본원인을 손에 쥐고도 재현 가능한 *다른*
결함으로 갈아타 엉뚱한 곳을 고치게 된다.)

- **symptom_assertion 명시(필수)**: 재현 테스트에서 *어느* assertion이 티켓 증상인지 reproduction.json
  `symptom_assertion`에 적는다. base(미수정)에서 **그 assertion이 RED**여야 `symptom_red_confirmed=true`.
- **증상 assertion이 base에서 GREEN인데 다른 게 실패 → `reproduction_inadequate`**: 재현이 아니라
  **셋업 부족**이다. red_confirmed로 올리지 말고 셋업을 고친다(아래). 그 다른 결함으로 **갈아타지 말 것**.

### 강한 가설이 재현 안 되면, 가설이 아니라 *셋업*을 먼저 의심한다 (anti-pivot — D-2)

근본원인 가설이 **고신뢰**(기존 회귀테스트가 가리킴 / 알려진 패턴 — stale cache·env·타이밍·head 추적
누락)인데도 테스트가 RED가 안 되면, 자동으로 "가설 falsified"로 폐기하지 말 것. 순서:
1. 증상의 **필요조건**을 적는다(증상을 해소시키는 이벤트가 없는 구간, 특정 타이밍, 계정 클래스, fee 관계 등).
2. 그 조건을 **테스트 셋업에 실제로 구성**한다(아래 idle-window 등).
3. 그래도 RED가 안 나오면 *그때* 가설을 강등. 더 쉽게 재현되는 *다른* 결함은 기록만 하고, "이게 티켓
   증상인가"를 판정한 뒤에만 채택한다.

### 해소 이벤트 차단 구간 프리미티브 (staleness · persists-then-clears 증상 — D-3)

"트리거 후 한동안 지속되다 어떤 이벤트 뒤에 해소"되는 증상(stale 캐시/env, head 추적 누락)은 **그 해소
이벤트가 일어나지 않는 구간에서만** 발현한다. 먼저 해소 이벤트를 찾는다(`root-cause-lifecycle` 스텝 5).
재현은 트리거 후 그 이벤트를 일으키는 입력을 멈춘 구간을 **지속**시키고, 그 구간 *안에서* 증상을 assert해야
한다. 해소 이벤트가 일어나면 증상이 사라진다(= 재현 실패). 이 구간이 symptom_assertion의 RED 조건이다.
어떤 이벤트가 해소시키는지는 추적과 knowledge 색인에서 얻는다. 이 파일에 적지 않는다.

## reproduction.json (세 에이전트가 공유하는 계약)

`tier`가 분기 키다. 공통 필드 + 티어별 필드:

```jsonc
{ "tier": "simulation",                 // "simulation" | "e2e" | "e2e_go"
  "symptom_assertion": "<티켓 증상을 인코딩한 그 assertion id/설명>",  // D-1: 어느 assertion이 '증상'인가
  "symptom_red_confirmed": true,         // D-1: 그 symptom_assertion이 base에서 RED인가 (= red_confirmed의 진짜 조건)
  "red_confirmed": true,  "red_output": "<failure tail>",   "authored_cycle": 1,
  "green_confirmed": null, "green_at_head": null, "red_at_parent": null,

  // tier == "simulation" (Go 인-프로세스, go-stablenet 트리):
  "test_name": "<TestName>",
  "test_file": "<go-stablenet 내 경로>", "package": "<pkg>",
  "run_cmd": "go test -run '<TestName>' ./<pkg>/...", "race": false,

  // tier == "e2e" (chainbench DSL 케이스 두 개, chainbench 저장소 — 위 "e2e 티어" 절):
  "slug": "<증상을 기술한 짧은 이름; 티켓 번호 금지>",
  "chain_preset": "stablenet-bp4",                             // 두 케이스가 함께 쓰는 망 (id 또는 extends 대상)
  "cases_dir": "<CHAINBENCH_DIR>/tests/tc/go-stablenet/repro/<slug>",
  "setup_case": "01-setup.json",
  "symptom_case": "02-symptom.json",                           // symptom_assertion 은 이 케이스 안의 단정
  "binary_build_cmd": "make gstable",                          // ← 활성 팩 verification.build.binary_cmd (예시값; 하드코딩 아님)
  "red":   { "setup": "PASS", "symptom": "FAIL", "session": "<chainbench_run 의 session 경로>" },
  "green": { "setup": null,   "symptom": null,   "session": null },
  "cases_sha256": { "setup": "<hex>", "symptom": "<hex>" },     // RED 확정 시 analyzer가 기록, evaluator가 대조
  "idle_window": "<선택: 해소 이벤트를 막은 구간 — staleness 증상일 때>",

  // tier == "e2e_go" (chainbench tests/e2e 의 게이트된 Go 테스트 — DSL로 표현 못 할 때만):
  "test_name": "<TestE2E_...>",
  "test_file": "<CHAINBENCH_DIR>/tests/e2e/<file>_test.go",
  "run_cmd": "GSTABLE_BIN=<빌드 경로> go test -tags e2e -run '<TestE2E_...>' ./tests/e2e/" }
```
e2e의 `red_output`은 실행 출력의 케이스별 상태 줄(`{seq} {id} {status}`, `pass=.. fail=..`)이다.
티어별 필드는 해당 티어일 때만 쓴다(`test_name`·`test_file`·`run_cmd`는 simulation과 e2e_go가 이름만 같고 뜻은 티어를 따른다).
analyzer가 `tier`+RED 필드를, evaluator가 GREEN 필드를 채운다. implementer는 읽기만(+ simulation은 커밋).

## loop-until-green (bug 사이클)

evaluator가 GREEN 못 보면 → 실패문서 → analyzer가 "무엇을 놓쳤나" 재분석(재현 테스트 **재사용**) →
planner plan-fix → implementer 재수정 → evaluator 재검증. `max_eval_cycles`까지. 재현 테스트는
변하지 않으므로 **같은 잣대로** 수렴 여부를 측정한다.

## 워크드 예 — txpool fee-payer drift (압축)

증상: 풀 포화 시 정상 fee-delegation tx가 부당 거부.
- RED(analyzer): `TestReproduce_FeePayerDriftRejectsValidTx` — 풀을 채우고 퇴출 유도 후 정상 FD tx
  전송이 거부됨을 assert. 현재 코드에서 **FAIL**(거부됨) = 재현 확인.
- CARRY(implementer): 위 테스트를 먼저 커밋 → truncatePending 퇴출 경로에 fee-payer 채무 해제 추가
  (수정용 단위테스트 TDD) → 재현 테스트 로컬 GREEN 확인.
- GREEN(evaluator): 재현 테스트 재실행 → **PASS**(정상 tx 수락). parent 커밋에선 여전히 FAIL → red→green 증명.

---
한 줄 트리거: **재현 테스트로 RED부터 보고 → 그 테스트는 건드리지 말고 코드로 GREEN을 만든다 → 재실행으로 닫는다.**
