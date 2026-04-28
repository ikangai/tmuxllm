# Task 7 — Empirical Validation Results

**Date:** 2026-04-28
**Plan:** `2026-04-28-bucket-as-content-carrier.md` Task 7
**Verdict:** **Pass criteria not met. Architectural premise partially wrong. Don't tune thresholds — write a follow-up plan instead.**

## Run

```sh
cd /tmp/tmuxllm-bench/run-gemini-v2
tmuxllm --profile profile-gemini.yaml --trace --json --no-dispatch '<blog post task>'
```

## Outcome vs baseline

| | Baseline (pre-revision) | Post-revision | Δ |
|---|---|---|---|
| LLM calls | 44 | 44 | **0%** |
| Decisions | 34 | 42 | +24% |
| Input tokens | 1,314,868 | 999,018 | -24% |
| Output tokens | 8,125 | 2,431 | -70% |
| Wall time | 136 s | 130.8 s (cut at limit) | ≈ same |
| Cost | $0.66 | $0.51 (partial) | n/a — incomplete |
| Status | success | error: OpenRouter "Key limit exceeded" | **incomplete** |

**Bucket telemetry** (new in post-revision):
- 75 events landed
- **2 bucket releases** (both `cause="capacity"`, with 19 and 12 drips, total weight 25.5 and 16.5)

## Pass-criteria evaluation

| # | Criterion | Result |
|---|---|---|
| 1 | ≥30% fewer LLM calls | **MISS** (0% reduction) |
| 2 | Per-call input regression ≤10% | **PASS** (24% _reduction_, but partial-run artifact) |
| 3 | Total cost ≥20% lower | **INCONCLUSIVE** (run cut at API limit) |
| 4 | No quality regression | **INCONCLUSIVE** (task did not complete) |

## Why criterion 1 missed — and why it was wrong to begin with

The plan predicted "4–6× reduction in cycles by replacing structural HIGH with content-weight bucketing." That prediction assumed the bucket gates how often the reasoner wakes. **It does not.**

Looking at `reasoner.py::reason_loop` and `gates.py::wait_for_settling`:

```python
async def wait_for_settling(interrupt, window_s, *, priority=None):
    while True:
        interrupt.clear()
        try:
            await asyncio.wait_for(interrupt.wait(), timeout=window_s)
        except TimeoutError:
            return       # ← returns after window_s of silence,
                         #   regardless of whether interrupt ever fired
        continue
```

`wait_for_settling` returns after `window_s` (default 300 ms) of pane silence — **whether or not the bucket tipped**. The reason_loop then makes a decision, dispatches, and loops back to settling. So the cycle rate is set by `settling_window_s + LLM_call_time + dispatch_time`, **not** by bucket tip frequency.

In the run we just observed:
- Bucket tipped 2 times in 130.8 seconds
- Reasoner made 42 decisions in the same window
- 40 of those decisions occurred without an intervening bucket tip

The bucket succeeded in carrying content (`bucket_release` rode in 2 payloads with rich trajectory information). It also reduced mid-stream cancellations (10 in baseline → 2 here, because fewer epoch bumps mid-LLM-call). But it did **not** reduce reasoner call count, and structurally it cannot — the settling-timeout path bypasses it.

## What the bucket-as-content-carrier work _did_ achieve

The plan was right about everything except the rate-limiter claim:

1. **Trajectory in the payload.** `bucket_release.drips` rides alongside the snapshot when fresh. The two releases in this run carried 19 and 12 events of structured causality.
2. **Score-based event weighting.** The hardcoded HIGH/LOW table is gone; per-Kind weights live in `_KIND_BASELINE` and can be tuned without code changes to the routing logic.
3. **Fewer mid-stream cancellations.** 42 decisions for 44 calls (95% productive) vs 34 for 44 (77% productive) in the baseline. Each cancellation is a wasted LLM call — 8 of them recovered.
4. **Per-call payload reduction.** 30K → 22.7K tokens per call (-24%). Hard to attribute cleanly because the run cut short, but consistent with the bucket consolidating per-pane-cycle state into structured drips rather than re-streaming raw scrollback.
5. **`bucket_release` JSONL records** persist for the tuning protocol in the plan's appendix.

## Recovery path

Per the plan: "If pass criteria miss: document the gap. Two recovery paths: (a) tune kind-baselines if mis-set, OR (b) write a follow-up plan describing what the data showed instead."

This is firmly **path (b)**. Tuning kind-baselines wouldn't change criterion 1 because the bucket isn't gating the rate. The actual rate-limiter is `wait_for_settling`'s timeout behaviour.

## Follow-up plan: actually gate the reason_loop on bucket tips

If we want the bucket to genuinely control call frequency, the reason_loop needs to wait for a bucket release — not a settling window. Three rough options for a follow-up plan:

1. **`wait_for_release` instead of `wait_for_settling`.** Block until `state.last_release` is non-None (or a priority interrupt fires). The reason_loop only runs when there's something new to react to. Settling-window logic moves into the bucket's max_wait_s watchdog, which fires after 30s of accumulated-but-unreleased weight.
2. **Two-phase waker.** Keep `wait_for_settling` but make it also require at least one tip since the last cycle. Fall through to a `wait` decision (not a fresh LLM call) on settling-timeout-without-tip.
3. **Cycle batching.** Reasoner only fires when N drips have accumulated since the last cycle, regardless of timing. Most aggressive.

Option (1) is the cleanest — it's what the original plan _meant_ when it said "the bucket gates the wake." Option (2) is a smaller change. Option (3) is a redesign.

Each has UX risk (longer perceived latency on simple goals) that needs measurement. Worth a separate plan with its own benchmark gate.

## What stays committed

The work in Tasks 1–6 stays. The architectural pieces are sound and useful — they just don't deliver call-count reduction on their own. Specifically:

- `Drip`, `BucketRelease`, `score_change` (composable primitives) ✅
- Bucket carries content; `cause` discriminator works ✅
- `_HIGH` set deleted; per-Kind weights in one table ✅
- `bucket_release` rides in payload and session log ✅
- One-shot `consume_release()` lifecycle ✅

What does **not** stay: the implication that this work alone reduced LLM call frequency. Pending the follow-up plan, that benefit is unrealised.

## Memory-worthy

For future plans that propose architectural changes intended to reduce LLM call rate: **trace the actual call-rate path before committing to numeric pass criteria**. The bucket's role looked load-bearing in the design doc but `wait_for_settling`'s timeout was the actual rate-limiter all along. A 30-minute read of `gates.py` + `reasoner.py` before writing the plan would have caught this.
