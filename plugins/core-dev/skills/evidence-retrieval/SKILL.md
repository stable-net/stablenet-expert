---
name: evidence-retrieval
description: "Retrieves code evidence from stablenet-knowledge before any reasoning about go-stablenet code: backend health gate, one get_for_task pack with a code_query, how to consume the pack, completeness calls, and what to do when a call fails. Use when an agent starts analyzing a symptom or ticket, or needs the callers, write sites or impact of a symbol. Shared by the agents that analyze code (diagnoser first)."
metadata:
  layer: step
  stage: understand
---

# evidence-retrieval — get the evidence before reasoning

All tools below are `mcp__plugin_core-dev_stablenet-knowledge__<name>`; the short names are the
`<name>` part. If a call reports an unknown tool, run ToolSearch once with
`select:` and the full names you need, then call normally.

## Contents
- Input, output, done condition
- Steps
- When a call fails
- Stop path

## Input, output, done condition

- Input: the problem text (symptom or ticket summary) and, when given, a path to look at first.
- Output: the evidence pack in your working context, and a `retrieval:` record where the
  calling agent's document says to write it.
- Done when: the backend status is recorded and `cks_context_get_for_task` returned a pack, or
  the stop path below was taken.

## Steps

Do them in order. Steps 1 and 2 come before any grep or Read of the target repository.

- [ ] **1. Health.** Call `cks_ops_health`. Record `status` and `backends`.
  `serviceable == true` (graph and semantic index both usable) → step 2.
  `serviceable == false` (`degraded` and `down` both count) → stop path.
- [ ] **2. Pack.** One call, not a sweep of granular tools:
  `cks_context_get_for_task(prompt = <problem text + key requirements + scope>, code_query = <the same task in code vocabulary>)`.
  Always pass `code_query`: 1-3 English sentences naming what the code that must change does
  and the identifiers, types, packages and files you expect there, taken from the problem text,
  the domain pack and error text. The pack's first semantic search uses it instead of the
  prompt, because a symptom-only prompt rarely shares vocabulary with the owning function.
  Name only what you have grounds for; a guessed identifier pulls in look-alikes.
  A failed call after retries → stop path (see "When a call fails").
- [ ] **3. Consume the pack.**
  - Cite the bodies the pack returned. Do not Read those spans again; Read only spans the
    pack did not include. A `degraded: true` body is a head snippet: fetch the file only if
    the tail matters.
  - Use `graph_neighbors` first for "who calls this / what does it call". Call
    `cks_context_find_callers` / `cks_context_find_callees` only for directions or depths the
    pack does not cover.
  - Knowledge chunks (invariant, convention) state expected behavior. Use them to seed or
    prune hypotheses. A rule makes a hypothesis a candidate only; when a rule contradicts
    observed runtime behavior, runtime wins and you record the discrepancy.
  - For the rules of one specific file: `cks_context_find_invariants(file=<file>, tier_min=1)`
    and `cks_context_get_conventions(package_prefix=<pkg>)`.
- [ ] **4. Completeness.** For anything touching shared or derived state, a public symbol, or
  a symbol with more than one call site: `cks_context_impact_analysis` (who assumes the old
  behavior), and for `consensus/**`, `core/txpool/**`, `core/state/**`, `miner/**`,
  `systemcontracts/**` also `cks_context_concurrency_impact`. One private function with a
  single call site and no shared state may stop at the pack plus one `cks_context_find_callers`.
  A missed caller or write site costs more than the call that would have found it.
- [ ] **5. Follow-ups, only for a gap you can name.** `cks_context_semantic_search` for a
  meaning-based hit the pack missed, `cks_context_get_subgraph` (depth 2, `max_total` 200;
  depth 1 on the primary seed when the change is simple and local),
  `cks_context_change_history`, `cks_context_search_text`, `cks_context_find_symbol`,
  `cks_context_review_function`, `cks_context_value_dependencies`. grep and Read complement
  the pack for spans it did not include; they do not replace it on a serviceable backend.
- [ ] **6. Freshness.** Call `cks_ops_freshness`. Stale (indexed head differs from the current
  head, or changed files listed) → `cks_ops_index({ mode: "incremental" })`; if that is
  unavailable or fails, record "index stale; analysis may miss recent changes" and continue.
  When the caller works on a pinned base commit and the index was built from a different
  commit, re-indexing cannot fix it → stop path with reason `CONTAMINATED`.

## When a call fails

Retry a call that errors or times out up to 2 times before it counts as failed. Then decide by
what failed, and record the decision:

| Failed | Decision |
|---|---|
| `cks_context_get_for_task` | stop path: there is no evidence base |
| `cks_context_find_callers`, `cks_context_impact_analysis`, `cks_context_concurrency_impact` | record `retrieval: DEGRADED — <what is missing>` and proceed; the gap is stated, not silent |
| any step 5 or step 6 tool | note it and proceed |

## Stop path

Record `Retrieval backend: NOT SERVICEABLE — <status>: <reason>` (or `CONTAMINATED — served
<commit>, expected <commit>`), do what the calling agent's document says for a blocked run,
and stop. Do not produce an analysis from grep and Read alone.
