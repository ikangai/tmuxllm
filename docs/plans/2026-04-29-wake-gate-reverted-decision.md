# Decision: Wake-Gate Reverted; Bucket Stays as Content-Carrier Only

**Date:** 2026-04-29
**Status:** Accepted — reverted in commits `41f14b0` (gates/reasoner/agent) → `82fd05c` (heartbeat) → `4545498` (defaults).
**Closes:** `2026-04-29-bucket-as-wake-gate.md` and its three validation-results docs.

---

## TL;DR

The wake-gate (`wait_for_release`) and the supporting heartbeat / bootstrap-release machinery have been removed. The reasoner is back to the time-triggered `wait_for_settling` loop. The bucket still accumulates a `BucketRelease.drips` trajectory and ships it in the payload — that part stays — but it no longer gates *when* the agent wakes up.

If you're considering re-introducing a bucket-driven wake-gate: **read this first**, then read the three Task-4 validation docs, then read the autoresearch session log. Nothing in those motivates a reattempt.

## What we tried

| Phase | What | Outcome |
|---|---|---|
| Plan | `2026-04-29-bucket-as-wake-gate.md` — bucket controls reasoner cadence | Predicted ~11 calls vs 44-call baseline (4× reduction) on the YouTube-blog task |
| Task 4 v1 | First validation run | Blocked on OpenRouter quota |
| Task 4 v2 | + sticky-watchdog | Sensor stalled mid-task — uncovered the pre-existing dead-hooks bug (`set-hook -t <pane>` silently fails to register on detached single-pane sessions). Documented in `2026-04-29-sensor-stall-investigation.md`. |
| Task 4 v3 | + sensor fix (pipe-pane / heartbeat / content-hash diff) | Mechanism works perfectly (no stalls; multi-source events active). All four pass criteria fail: 29 calls vs target ≤26, +25% per-call input regression, $0.52 cost, **agent never solved the API-discovery loop because slower cycles meant fewer course-correction attempts per minute**. Documented in `2026-04-29-wake-gate-task4-validation-results-v3.md`. |
| autoresearch | New cli-suite (10 deterministic CLI tasks) — three iterations sweeping `max_wait_s` and heartbeat | Best metric 27 vs baseline 34 (~21 %), but the 27 was timeout artifact; real headroom ≤2 calls (~6 %). All bucket parameter changes shifted the metric within ±2 of each other — no signal worth chasing. |

## Why it's not worth keeping

1. **Flat optimization landscape.** Every bucket knob (`capacity`, `leak_rate`, `max_wait_s`, per-Kind weights, heartbeat interval) shifts the metric within a ~7 % band on the cli-suite. No single dial dominates. That's the signature of a system whose call count is set by something else — namely **the number of decision points in the task**, not by **how often we wake the agent**.
2. **Prompt caching collapses the cost-pressure case.** With Anthropic-style ephemeral caching, the goal + system + tools prefix is ~80 % of input tokens and gets cached after the first call. So 4× more calls only pays ~1.4× the original input cost. The wake-gate was sized for a no-caching world.
3. **Negative quality interaction on hard tasks.** The Task 4 v3 benchmark showed the failure mode clearly: when the agent's progress depends on rapid feedback iterations against an unfamiliar API surface, slower cycles starve the agent of error signals. Same model, same task, fewer cycles → couldn't solve it.
4. **Significant complexity tax.** Six modules, ~600 lines added across `gates.py`, `reasoner.py`, `agent.py`, `bucket.py`, `pipeline.py`, plus a regression test for an indefinite-block primitive. A time-triggered loop is `await wait_for_settling(interrupt, window_s, priority=...)` and was already there.

## What was reverted

- `gates.py` — `wait_for_release` removed; `wait_for_settling` stays.
- `reasoner.py` — `reason_loop` calls `wait_for_settling` with the historical `(interrupt, settling_window_s, priority)` signature; the `wait` and `observe` decision-name special cases (folded into the wake-gate) are restored.
- `agent.py` — bootstrap synthetic release removed; system-prompt mention of `cause="bootstrap"` removed.
- `bucket.py` — `BucketRelease.cause` Literal restored to `{"capacity", "max_wait", "priority"}`.
- `events.py` / `bucket.py` / `pipeline.py` — `Kind.HEARTBEAT`, its baseline weight, and the scan-loop heartbeat-emission branch all removed. `PipelineRunner.heartbeat_s` field gone.
- `state.py` — `max_wait_s` default restored to 30.0 (autoresearch's iter-1 keep at 60 was a timeout artifact).
- `tests/test_wait_for_release.py` deleted; bootstrap-cause tests in `test_bucket_release.py` and `test_agent.py` removed; wake-gate-specific reasoner tests adapted to settling semantics.

## What was kept

- **Sticky-watchdog in `_leak_to`.** Independent bug fix to the bucket's own `max_wait_s` clock — drips that fully leak before max_wait elapses still arm the watchdog. Useful even when max_wait isn't load-bearing for the reasoner.
- **`BucketRelease` + `Drip` trajectory in the payload.** This is the part the bucket actually does well: a structured "what changed since last call" timeline carried alongside the snapshot. Independent of *when* the reasoner wakes.
- **Sensor fix** (`pipe-pane` filter + `CONTENT_CHANGED` from capture-pane diff) — addresses a long-standing latent bug where `alert-activity` hooks never fired in production. Useful regardless of wake mechanism.
- **dotenv loader** in `cli.py` — orthogonal.
- **`bench/cli-suite/`** — keeps as a regression benchmark for future bucket / sensor work. Was the right harness, just attached to the wrong optimization target.
- **The autoresearch session log** (`autoresearch-results.tsv`, gitignored) and the per-task logs in `/tmp/cli-bench-logs/` — historical reference only.

## When you might revisit

- **Stronger cost pressure**: a model with no prompt caching and high per-input token price, on a bursty workload where most calls would be redundant. Today's models don't fit; future-cheap-model-with-no-cache might.
- **A genuinely batch task** where many quick decisions are *worse* than fewer big decisions — e.g. running a 10-minute test suite and producing one summary, where rapid intermediate cycles are noise. Current cli-suite tasks don't have this shape.
- **A different metric than call count**: optimize for *agent quality on long-tail decisions* (per-cycle decision quality) where bucket trajectories give the LLM more context per call. Hard to measure mechanically; requires a different harness.

If you go back: pre-emptively define the verify metric so call-count alone can't game it (the Task 4 plan's mistake). Use a fixture whose call count is bounded by the task's intrinsic decision points, not by agent confusion (the YouTube-blog task's mistake).

## Lessons that generalize

1. **The bucket's job ≠ the reasoner's wake gate.** Conflating "accumulator of recent context" with "rate-limiter for downstream work" was the root error of the wake-gate plan. Two roles, two designs.
2. **Verify the actual rate-limiter path before sizing rate-reduction work.** Captured separately in `feedback_trace_call_rate_path_before_pass_criteria.md` — the lesson held a second time.
3. **A throttled reasoner surfaces upstream silent failures.** The Sensor stall (Task 4 v2) was a pre-existing dead-hooks bug masked by the high-frequency time-triggered reasoner. The wake-gate didn't cause it; it just stopped hiding it. The Sensor fix stays, regardless of which wake mechanism wins.
4. **Six knobs that all shift a metric within noise = no signal.** When parameter sweeps stay within 7 %, the optimization isn't "find the right tuning"; it's "this isn't the lever". Stop tuning, redesign or abandon.
5. **Prompt caching changes the cost calculus.** Plans that motivate themselves on "fewer calls = lower cost" should re-derive the case in a post-caching world before committing.

## Memory note

> Three Task-4 validation runs and one autoresearch session (10 iterations planned, 3 executed before pause) all failed to validate the bucket-as-wake-gate. The mechanism works; the metric it was supposed to move ≤6 % at best, and the cost-pressure rationale doesn't survive prompt caching. **Wake mechanism: time-triggered settling. Bucket role: content-carrier in the payload only.**
