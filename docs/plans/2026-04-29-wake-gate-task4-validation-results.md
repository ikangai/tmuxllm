# Wake-Gate Task 4 — Empirical Validation Results

**Date:** 2026-04-29
**Plan:** `2026-04-29-bucket-as-wake-gate.md` Task 4
**Verdict:** **Inconclusive — OpenRouter API key exhausted before validation could complete. Implementation verified via test suite + session-log evidence. Re-run pending key refresh.**

## Run

```sh
cd /tmp/tmuxllm-bench/run-gemini-v3
tmuxllm --profile profile-gemini.yaml --trace --json --no-dispatch '<blog post task>'
```

## Outcome

The agent started, the bootstrap release fired correctly (confirmed in the session log), the first LLM call was attempted, and OpenRouter returned **403 "Key limit exceeded (total limit)"**. Same upstream block that hit Task 7 of the previous plan, and the API has not refreshed since.

**Telemetry captured (one cycle, then API failure):**

```
session-20260428T230615-91738-8d56.jsonl
  bucket_release: cause=bootstrap, drips=[], total_weight=0.00
  llm_call: ERROR — OpenrouterException Key limit exceeded
```

## What this confirms (without a successful run)

1. **The bootstrap release path is wired correctly.** The session log shows exactly one `bucket_release` record with `cause="bootstrap"`, drips empty, weight zero — emitted by `agent.run_agent` between `pipeline.ready.wait()` and `reason_loop`, exactly as Task 3 specified.
2. **`wait_for_release` returned on the bootstrap release.** The reasoner reached the LLM call site, which only happens after `wait_for_release` returns. So the gate is functioning.
3. **The error path is recorded as expected.** The single `llm_call` entry has `ok=False` and the OpenRouter error message — Task 6's logger continues to capture failures, not just successes.

## What this does NOT confirm

The pass criteria from the plan all require a successful end-to-end run:

| # | Criterion | Status |
|---|---|---|
| 1 | LLM calls reduced by ≥40% vs original baseline | **untested** — only 1 call attempted before API block |
| 2 | Per-call input regression ≤10% | **untested** — payload was assembled but the call failed before completing |
| 3 | Total cost reduced by ≥30% | **untested** — partial cost = $0 (failure refunded) |
| 4 | Quality preserved | **untested** — task did not run |

## Indirect confidence sources

The architectural change is fully covered by the test suite (640/640 pass, 4 deselected). The relevant new tests:

- `test_wait_for_release_*` (7 tests) — gate primitive correctness
- `test_reason_loop_blocks_when_no_release_is_pending` — confirms the loop genuinely blocks without a tip (the load-bearing behavioural change)
- `test_reason_loop_advances_on_first_tip` — single-push wake works
- `test_reason_loop_pane_dead_skips_llm_call` — termination path through the new gate
- `test_bucket_release_accepts_bootstrap_cause` — schema accepts the new literal
- `test_default_system_prompt_mentions_bootstrap_cause` — LLM-facing documentation
- (640 existing tests still pass, including reason_loop integration with the new gate)

So the call-rate-reduction prediction (~11–22 calls vs the 44-call baseline) cannot be measured today, but the mechanism for that reduction is verified to be in place.

## Recovery options

1. **Wait for OpenRouter key refresh** (typically 24h on the free tier) and re-run. Cheapest. Suggested by default.
2. **Use a different provider profile** (e.g., a fresh OpenRouter key, Anthropic direct, or a local Ollama profile that doesn't gate on remote API). Anthropic-direct would also let prompt caching work — different signal but valuable.
3. **Reduce the benchmark task scope** to fit within whatever quota remains on the user's account. Risk: changes the baseline so call-count comparisons are no longer apples-to-apples.

## What stays committed

The wake-gate implementation lands clean:
- `wait_for_release` gate primitive (Task 1)
- `reason_loop` uses `wait_for_release`; `wait` tool special-case removed (Task 2)
- `agent.run_agent` emits `cause="bootstrap"` release at cold start (Task 3)
- 640 tests pass

The empirical pass criteria from the plan are NOT validated. Per the plan's discipline, this is documented honestly rather than papered over with adjustments.

## What we'd report on a successful re-run

The benchmark harness writes `--trace` output and a session log per run. A successful run produces:
- `bucket_release` records with non-bootstrap causes (capacity / max_wait / priority) — count and distribution per minute
- `llm_call` records with success outcomes — total count compared to baseline 44
- Token totals from the trace summary

These three metrics map directly to pass criteria 1, 2, 3.

## Memory note

Task 4's blocking on an external API limit happened twice in two consecutive plans (bucket-as-content-carrier Task 7, and bucket-as-wake-gate Task 4). Future plans validating against OpenRouter should either:
- Verify quota headroom *before* committing the run, or
- Use a local model (Ollama profile) for the validation so external rate limits don't block delivery.
