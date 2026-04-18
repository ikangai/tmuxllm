# Shishi-odoshi Bucket — Implementation Plan

**Date:** 2026-04-18
**Design:** `2026-04-16-tmux-llm-observation-loop-design.md` §5 "Shishi-odoshi bucket"
**Status:** Ready to execute

---

## Goal

Add a weighted, leak-decaying accumulator in front of the LOW-tier wake-up path so that (a) subthreshold dribbles eventually tip under a max-wait watchdog, (b) sustained low-rate chatter drains away without tipping, (c) HIGH-tier behavior is unchanged (instant tip).

## Out of scope

- Weight tables beyond `activity_weight`.
- Per-profile parameter overrides (add in Phase 1).
- Changes to the Reasoner / Dispatcher.
- Changes to NOISE/HIGH classification rules.

## Invariants to preserve

From `test_state.py` / `test_classifier.py`, these must keep passing unchanged:

1. HIGH tier → epoch++, interrupt set, logged.
2. NOISE → dropped.
3. Event log bounded / evict-by-monotonic.
4. Clearing the interrupt does not roll back the epoch.

New invariant:

5. LOW tier → logged; epoch/interrupt change iff the bucket tips.

---

## Task sequence

Each task is (fail → verify → implement → verify → commit). No task commits unless both `pytest -m "not e2e"` and `ruff check .` pass.

### Task 1 — `ShishiOdoshiBucket` unit, in isolation

**Location:** add `ShishiOdoshiBucket` class in `src/tmuxllm/state.py` (same file as `AgentState`; it's intimate with the epoch/interrupt semantics and small enough not to deserve its own module).

**New test file:** `tests/test_bucket.py`. All tests use `monkeypatch` on `time.monotonic` for determinism, matching the pattern in `test_state.py::test_evict_older_than_returns_and_drops`.

Cases (one test per case):

1. `test_fresh_bucket_reports_no_tip_on_first_drip_below_capacity`
2. `test_drips_summing_to_capacity_tip`
3. `test_tip_drains_bucket_to_zero`
4. `test_leak_drains_level_linearly_over_time`
5. `test_sustained_below_leak_rate_never_tips` (5s × 1Hz drips at weight=0.5, leak=1.0/s → never tips)
6. `test_max_wait_watchdog_tips_via_poll_with_no_further_drips`
7. `test_max_wait_watchdog_does_not_tip_when_bucket_empty`
8. `test_poll_before_any_drip_is_noop`
9. `test_leak_never_goes_negative` (poll way into the future; level stays at 0)

**Implementation note:** state fields `level`, `first_nonempty_mono`, `last_leak_mono`, plus params `capacity`, `leak_rate`, `max_wait_s`. Methods `drip(weight, now_mono) -> bool`, `poll(now_mono) -> bool`. Internal `_leak`, `_check_tip`, `_drain`. No threading, no asyncio — pure dataclass.

**Gate:** all 9 bucket tests green, no ruff complaints.

### Task 2 — wire `AgentState` to the bucket

**Code changes in `state.py`:**

- `AgentState` gets a `bucket: ShishiOdoshiBucket = field(default_factory=ShishiOdoshiBucket)`.
- `push(ev)`:
  - NOISE → drop (unchanged).
  - HIGH → append, epoch++, interrupt set (unchanged).
  - LOW → append, call `bucket.drip(weight_for(ev), time.monotonic())`; if True → epoch++, interrupt set.
- New method `tick(now_mono: float | None = None) -> bool` that calls `bucket.poll(now_mono or time.monotonic())`; if tip → epoch++, interrupt set; returns whether a tip happened.
- Weight lookup: a module-level `_WEIGHTS: dict[Kind, float] = {Kind.ACTIVITY: 1.0}`, default 1.0 for any LOW kind not listed.

**New tests in `test_state.py`:**

- `test_low_tier_event_does_not_bump_epoch_when_below_bucket_threshold` (replaces/clarifies existing `test_low_tier_event_does_not_bump_epoch`, which stays — the new test is stricter with specific capacity).
- `test_low_tier_burst_above_capacity_bumps_epoch_once` (push many LOW events, epoch goes from 0 → 1, not 1 → N).
- `test_low_tier_burst_sets_interrupt_flag`.
- `test_tick_fires_max_wait_watchdog` — push one LOW event, advance monotonic clock past `max_wait_s`, call `state.tick()`, epoch should be 1.
- `test_tick_is_noop_when_bucket_empty`.
- Regression: existing HIGH / NOISE / eviction tests still pass untouched.

**Gate:** `pytest tests/test_state.py tests/test_bucket.py tests/test_classifier.py -v` green.

### Task 3 — wire the pipeline's 100ms scan loop to call `state.tick()`

**Code changes in `pipeline.py`:**

- In `scan_loop`, after `await scanner.scan_once()`, also call `self.state.tick(time.monotonic())`. No new task — piggybacks on the existing 100ms cadence.

**New tests in `test_pipeline.py`:**

- `test_scan_loop_calls_state_tick` — patch `AgentState.tick` with a counter; run pipeline briefly; assert counter ≥ 1.
  Actually — `tick` is a method; I'll add a real test that verifies the max-wait watchdog fires end-to-end by:
    - Constructing an `AgentState` with a small `max_wait_s` (e.g. 0.05s) and `leak_rate=0.0` (no drain).
    - Pushing one `ACTIVITY` LOW event (no tip yet).
    - Driving the pipeline briefly (real `PipelineRunner` against the existing tmux-fixture pattern, if viable) OR — simpler — unit-testing `scan_loop`'s core via a helper, since adding a full tmux spin-up for this test is overkill.
  Decision: write one unit test in `test_state.py` that monkeypatches `time.monotonic` and verifies `state.tick()` fires the watchdog; add one integration smoke test in `test_pipeline.py` that just confirms `scan_loop` calls `state.tick` (via subclass-and-spy on `AgentState` — override `tick` to set a flag).

**Gate:** `pytest -m "not e2e"` all green.

### Task 4 — documentation + commit

- Cross-link: add a one-liner in `README.md` under architecture (if one exists and describes the pipeline) referencing the bucket.
- Commit with message body citing design doc decision 11.

**Gate:** full suite green, `ruff check . && ruff format --check .` clean.

---

## Risks

- **Per-event monotonic time read cost.** `time.monotonic()` is a syscall wrapper; called per LOW event it's fine (already called on every push for the log). Confirmed by existing code path.
- **Bucket parameter defaults wrong for real workloads.** Accepted — Phase 0 ships defaults; tuning deferred to real traces.
- **Pipeline tests may be flaky under load.** Mitigation: keep watchdog timing at ~50ms+ in tests; don't race wallclock.

## Success criteria

1. New design-doc invariant holds in code: wakes happen iff bucket tips.
2. Existing test suite still green (no regressions).
3. `pytest tests/test_bucket.py` and new `test_state.py` cases exercise all three tip conditions (threshold, watchdog, leak-prevents-tip).
4. No new public API outside `ShishiOdoshiBucket` and `AgentState.tick`.
