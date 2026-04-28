# Bucket as Wake Gate — Implementation Plan

**Date:** 2026-04-29
**Continues:** `2026-04-28-bucket-as-content-carrier.md` and its Task 7 results
**Status:** Ready to execute

---

## What this plan does

Make the bucket actually control reasoner call frequency. The previous plan made the bucket carry content; this one makes it gate the wake.

## Why the previous plan didn't deliver call-count reduction

Per `feedback_trace_call_rate_path_before_pass_criteria.md` and the Task 7 writeup: `wait_for_settling` returns after `window_s` of pane silence regardless of whether the bucket tipped. The reason_loop's actual rate-limiter is `settling_window_s + LLM_call_time`, not bucket-tip frequency. In the empirical run we measured **2 bucket releases vs 42 reasoner decisions** — 95% of decisions ran without an intervening tip.

This plan replaces `wait_for_settling` with `wait_for_release` so the loop actually blocks on the bucket.

## Trace of the current rate-limiter path

Read `src/tmuxllm/gates.py` and `src/tmuxllm/reasoner.py::reason_loop`:

```python
# gates.py:37-43 — the load-bearing TimeoutError → return
while True:
    interrupt.clear()
    try:
        await asyncio.wait_for(interrupt.wait(), timeout=window_s)
    except TimeoutError:
        return        # ← returns regardless of whether bucket tipped
    continue
```

```python
# reasoner.py:384-389 — the loop calls into wait_for_settling on every iteration
while True:
    await wait_for_settling(self.state.interrupt, self.settling_window_s, ...)
    # ... reason, dispatch, loop back
```

So the cycle proceeds whenever `settling_window_s` of pane silence elapses, *not* when something interesting happens. That's what we're fixing.

## The change in one sentence

Replace `wait_for_settling(interrupt, window_s)` with `wait_for_release(state)` — block until `state.last_release` is non-None or `state.priority` fires; never time out.

## Out of scope (this plan)

- Tuning bucket defaults (`capacity`, `leak_rate`, `max_wait_s`). The current values are inherited from the previous plan; this plan doesn't change them. If Task 4's benchmark shows a tuning need, that's a separate plan.
- `score_change` content_weight (still deferred).
- Multi-source watchers.
- Removing the `wait` tool's special-case in reason_loop. Once `wait_for_release` is in place, the case becomes redundant; this plan removes it.
- Profile schema changes. Existing `layer2_max_age_s` and friends keep working.

## Invariants to preserve

1. **Priority bypass.** `force_release` (sudo / `[y/N]` / PANE_DEAD path) sets `last_release` and `priority` — both routes wake the loop immediately. No regression.
2. **PANE_DEAD termination.** Reasoner still synthesises a terminal `done(error)` on `state.pane_dead` after the wait returns. Sticky-flag invariant intact.
3. **Mid-stream cancellation.** `reason_once_cancellable` keeps its `state.epoch` watcher; new epoch bumps still abort in-flight LLM calls.
4. **`max_wait_s` watchdog still fires.** It's now the floor on how long the loop sleeps when nothing accumulates — preserving the agent's ability to wake on silent commands without indefinite hang.
5. **Dispatcher epoch CAS.** Still rejects stale decisions if the epoch advanced between reasoning and dispatching. Unchanged.
6. **Telemetry never crashes the loop.** Existing pattern preserved.

## New invariants

7. **`wait_for_release` blocks until release-or-priority.** No timeout return. The bucket's `max_wait_s` watchdog provides the maximum-sleep floor inside the bucket itself.
8. **Cold start: agent.py emits a synthetic bootstrap release** before calling `reason_loop`, so the first iteration isn't deadlocked waiting for a tip that hasn't happened.
9. **A consumed release stays consumed.** The first cycle reads it via `consume_release()`; subsequent cycles wait for the next genuine tip — no double-firing on the same release.

---

## Architecture sketch

```
Pipeline events → State.push → Bucket
                                  │
                                  ├─ (capacity / max_wait / priority) ─► tip
                                  │       └► state.last_release set
                                  │       └► state.epoch++
                                  │       └► state.interrupt.set()
                                  ▼
                              reason_loop:
                                  wait_for_release(state)  ◄── NEW
                                  │
                                  ├─ block until last_release is not None
                                  │  OR priority fires
                                  ▼
                              build_payload
                                  │ (consume_release reads & clears last_release)
                                  ▼
                              LLM call → Decision → Dispatcher
                                  │
                                  ▼
                              loop back to wait_for_release
                              (block until next tip — bucket gates the rate)
```

## Concrete numbers

The bucket's defaults:
- `capacity = 10.0`
- `leak_rate = 1.0` per second
- `max_wait_s = 30.0`
- `_KIND_BASELINE` for `ls`-shaped command: CMD_CHANGE(1.5) + TOOL_STARTED(0.5) + PROMPT_READY(2.0) + CMD_CHANGE(1.5) = 5.5 weight

So under the current scoring:
- One fast command: 5.5 weight → no tip from capacity. Watchdog fires after 30 s if no further work. The agent **batches ~2 commands** per reasoner cycle.
- Long silent command (`bun install`): start events ~2.0 weight, then silence → watchdog at 30 s.
- Burst command output: PATTERN_MATCH/ALT_SCREEN_CHANGE quickly tip at capacity.

Predicted behaviour for the Gemini benchmark (which previously took 42 decisions):
- ~22 commands per task at 1 reasoner cycle per ~2 commands = **~11 reasoner calls** (before the new bucket telemetry overhead).
- Even at 1 cycle per command = ~22 calls. Either way, ≥40% reduction.

The 30 s watchdog is the conservative floor. If the new agent feels sluggish, capacity or max_wait can be tuned downward without further code changes.

---

## Task sequence

Each task: failing test first → minimum implementation → all tests green + ruff clean → one commit. No task commits unless both `pytest -m "not e2e"` and `ruff check .` pass.

### Task 1 — `wait_for_release` gate primitive

**Files:**
- Modify: `src/tmuxllm/gates.py` — add `wait_for_release`
- Create: `tests/test_wait_for_release.py`

**Signature:**

```python
async def wait_for_release(state: AgentState) -> None:
    """Block until state.last_release is non-None OR state.priority fires.

    Unlike wait_for_settling, this does NOT time out. Indefinite waiting
    is the point — the bucket's max_wait_s watchdog provides the maximum-
    sleep floor by tipping the bucket on its own. When this returns,
    state.last_release is guaranteed non-None OR state.priority is set
    (the caller decides which to honor; build_rich_payload reads
    consume_release()).
    """
```

**Behaviour:**

- If `state.last_release is not None` at entry → return immediately.
- If `state.priority.is_set()` at entry → clear it, return.
- Else, race `state.interrupt.wait()` and `state.priority.wait()`. The first to complete wins.
- After the race wins on `interrupt`, check `state.last_release` is non-None (it should be, since `_tip` sets both). Defensive: if interrupt fired without a release (shouldn't happen), keep waiting.

**Tests** (one per case):

1. `test_wait_for_release_returns_immediately_when_release_exists` — entry condition
2. `test_wait_for_release_blocks_until_release_lands` — calls await on a future, push event that tips bucket, future resolves
3. `test_wait_for_release_returns_on_priority_set_at_entry` — preserves the entry bypass for sudo
4. `test_wait_for_release_returns_on_priority_set_during_wait` — async case
5. `test_wait_for_release_does_not_consume_release` — release stays in `last_release` for the payload builder to read
6. `test_wait_for_release_does_not_clear_priority_via_release_path` — only the priority-bypass path clears it
7. `test_wait_for_release_handles_interrupt_without_release` — defensive: if epoch was bumped without setting last_release (e.g., legacy code), don't return

**Gate:** 7 tests green. `wait_for_settling` stays in `gates.py` for now — Task 2 removes the call site.

### Task 2 — Reasoner uses `wait_for_release`; remove `wait` tool special-case

**Files:**
- Modify: `src/tmuxllm/reasoner.py` — `reason_loop` calls `wait_for_release` instead of `wait_for_settling`
- Modify: `tests/test_reasoner.py`

**Behaviour change:**

```python
# OLD
await wait_for_settling(self.state.interrupt, self.settling_window_s, priority=self.state.priority)

# NEW
await wait_for_release(self.state)
```

The `wait` tool special-case (lines 416–426) becomes redundant — `wait_for_release` already blocks until something interesting happens. Remove it. A `wait` decision falls through to the next loop iteration like `observe`.

**Tests:**

1. `test_reason_loop_blocks_until_first_release` — without a tip, the loop never advances (timeout the test at 0.5 s; assert no decision was emitted)
2. `test_reason_loop_advances_on_tip` — push event causing a tip, decision is emitted
3. `test_reason_loop_priority_bypass_still_works` — priority pattern hit wakes the loop immediately
4. `test_reason_loop_pane_dead_still_terminates` — sticky flag still drives termination
5. `test_reason_loop_wait_decision_no_longer_blocks_internally` — emitting `wait` doesn't deadlock; the loop just iterates back to `wait_for_release`
6. Update existing reason_loop tests in `test_reasoner.py` for the new wake gate (if they pushed HIGH events expecting immediate wake — most do this via `_make_state()` which still works because force_release sets `last_release`)

**Gate:** new tests green; existing reason_loop tests pass with at most cosmetic changes.

### Task 3 — Cold-start synthetic release in `agent.py`

**Files:**
- Modify: `src/tmuxllm/agent.py` — emit a bootstrap release after `pipeline.ready.wait()` and before `reason_loop`
- Modify: `tests/test_agent.py`

**Why:** Without a release at boot, `wait_for_release` blocks forever — the agent can't make its first decision until the bucket happens to tip from real events, and at boot there are usually none.

**Implementation:**

```python
# agent.py, just before await reasoner.reason_loop(...)
await pipeline.ready.wait()
# Bootstrap: synthesise an empty release so the first reason_loop iteration
# doesn't deadlock. The reasoner sees `bucket_release.cause="bootstrap"`
# in its first payload — the LLM treats this as "fresh start, no prior
# events, decide based on goal + initial pane snapshot."
state.last_release = BucketRelease(
    cause="bootstrap",
    drips=(),
    total_weight=0.0,
)
state.epoch += 1
state.interrupt.set()
```

This requires `cause` to gain a fourth literal value: `"bootstrap"`.

**Modify `BucketRelease` and `to_dict()`** (`bucket.py`) — `cause: Literal["capacity", "max_wait", "priority", "bootstrap"]`.

**System-prompt update** (`agent.py`) — extend the `bucket_release` paragraph to mention `"bootstrap"` is the cold-start wake.

**Tests:**

1. `test_agent_bootstrap_release_set_before_reason_loop` — mock `reason_loop`, assert `state.last_release` is non-None at entry
2. `test_agent_bootstrap_release_has_cause_bootstrap`
3. `test_bucket_release_accepts_bootstrap_cause` — pure-data dataclass test
4. `test_default_system_prompt_mentions_bootstrap_cause`

**Gate:** 4 new tests green; existing agent tests pass.

### Task 4 — Empirical re-run against the Gemini benchmark

**Procedure:** same task, same profile, same harness as Task 7 of the previous plan. Compare against:
- Original baseline: 44 LLM calls, 1.31 M input tokens, $0.66, 136 s, status=success
- Bucket-content-carrier (Task 7): 44 LLM calls, 999 K input tokens, $0.51 partial (cut at API limit)

**Pass criteria:**

1. **LLM calls reduced by ≥40% vs original baseline.** Target: ≤26 calls. Conservative — the prediction is much higher (~11 calls) but production noise might push it up.
2. **No more than ≤10 % per-call input regression.** Adding `bucket_release` content shouldn't blow up payload sizes meaningfully.
3. **Total cost reduced by ≥30 %.** Target: ≤$0.46. Combines fewer calls + similar per-call payload.
4. **Quality preserved.** Same definition as Task 7: HTML produced, ≥800 word blog content, ≥3 transcript-grounded named claims, agent reports `success`.

**If any criterion fails:**
- Failure on (1) but (4) succeeds → bucket defaults too generous. Tune `capacity` or `_KIND_BASELINE` per the previous plan's appendix; do NOT relax thresholds.
- Failure on (4) → agent missing wake-ups for important events. Likely needs `max_wait_s` reduction or a more aggressive priority list.
- Failure on (1) AND (4) → wrong design. Pause and write a third plan.

**Logging:** retain the `bucket_release` JSONL records from Task 6; add a comparison script that prints a side-by-side table from the three benchmark runs.

**Gate:** four pass criteria; if (1)+(2)+(3) pass and (4) is borderline, accept with a note.

---

## Migration / backwards compatibility

- **Profiles unchanged.** No new fields; existing values for `layer2_max_age_s` and friends keep working.
- **`wait_for_settling` stays in `gates.py`** for any external caller. Within tmuxllm only `reason_loop` used it; that single call moves to `wait_for_release`.
- **Tests outside the touched surface** keep passing. Reasoner tests using `_make_state()` (capacity=0.5) tip on every push, so the wake gate fires immediately just like before.
- **The session-log schema** gains the `"bootstrap"` cause value but the keys stay the same.

## Risks and signals

| Risk | Signal | Mitigation |
|---|---|---|
| Agent stalls on long silent commands | Reasoner sleeps > max_wait_s; benchmark's blog post task takes > 5 min | Watchdog still fires; if 30 s feels too slow, lower `max_wait_s` (one-line config change in profile or default) |
| Agent under-wakes on important state | Quality criterion (4) fails | The priority-pattern bypass already handles sudo / `[y/N]`; if a new pattern surfaces (e.g., interactive REPL), add it to `DEFAULT_PATTERNS` with `priority=True` |
| Bootstrap release confuses the LLM | First-decision quality regresses | The `bootstrap` cause is documented in the system prompt; LLMs handle "no prior context" decisions routinely |
| Latency-perception complaint | User says "agent feels slow" | Trace shows fewer-but-bigger LLM payloads (intended); if perception matters more than cost, lower `capacity` to make the agent more reactive |

## Estimated effort

4 tasks, **2–3 days** of focused work:

- Task 1: ~0.5 day. New gate primitive, 7 tests, no other surface touched.
- Task 2: ~1 day. The actual reason_loop change + reconciling existing reason_loop tests. Most reasoner tests use `_make_state()` which already tips on every push, so the wake gate fires immediately — minimal updates needed.
- Task 3: ~0.5 day. Bootstrap release + 4 tests.
- Task 4: ~0.5 day. Benchmark + writeup. Likely shorter than the previous Task 7 because the architectural prediction this time is grounded in actual code path tracing.

The previous plan's Task 4 (the architectural hinge) was the largest in that plan (~2 days). This plan has no equivalent — the change is local to one wait-call site plus a bootstrap shim.

## What this plan unblocks

Once the bucket genuinely gates the rate, three follow-ups become well-grounded:

1. **`content_weight` channel.** Adding line-shape diff to `score_change` matters more when it actually controls cycles. Deferred from the previous plan.
2. **Per-profile capacity tuning.** Profiles can tune the cost/responsiveness trade-off (e.g., a "patient" profile with capacity=20 for pure batch work, an "alert" profile with capacity=4 for interactive dev).
3. **Multi-source watchers.** When the framework tracks multiple panes/files/streams, attention priority can compare bucket levels across sources — the wake gate generalises naturally.

---

## Memory note

This plan exists because of a lesson learned the hard way:
> **Trace the actual rate-limiter path before writing pass criteria for rate-reduction work.**

Captured in `feedback_trace_call_rate_path_before_pass_criteria.md`. Future plans intending to change LLM call frequency should do the same `gates.py` + `reasoner.py` read first, and bake the trace into the plan's "How it works today" section. This plan does so above (§"Trace of the current rate-limiter path").
