# Bucket as Content Carrier — Implementation Plan

**Date:** 2026-04-28
**Revision:** 2 (post-review — scope cut, lifecycle added, tuning protocol)
**Supersedes (in role):** parts of `2026-04-18-shishi-odoshi-bucket-implementation.md` and `2026-04-16-tmux-llm-observation-loop-design.md` §5
**Status:** Ready to execute

---

## Goal

Restore the shishi-odoshi metaphor's full intent: the bucket is not just a wake-up signal but a **content carrier**. Pane events drip in weighted by a `score_change` function (replacing the hardcoded `Kind→Tier` table). When the bucket tips, both the wake AND the accumulated structured changes travel to the reasoner, alongside the existing snapshot. The reasoner sees ground truth (pane snapshot) AND causal trajectory (what mattered enough to wake).

This addresses three measured problems from the 2026-04-28 OpenRouter benchmark:

1. **The bucket is structurally inert.** In a 21-min Gemini run we logged 73 events; 100% were `Tier.HIGH`; the bucket never had anything dripped into it.
2. **Reasoner is over-woken on shell loops.** Each command produces 4 HIGH events: `CMD_CHANGE` (shell→cmd), `TOOL_STARTED`, `PROMPT_READY`, `CMD_CHANGE` (cmd→shell). Settling collapses bursts but a slow command still costs 2 cycles ("started" + "finished").
3. **No content-awareness in the wake decision.** A 200-line `cat` and a one-character typo emit identically-weighted ACTIVITY today. The system has no number to express "this small change matters" vs "this big change is just progress-bar noise."

## Scope: bucket + kind-baseline scorer only

This plan ships the **architectural hinge** — every event drips through the bucket, weighted by a per-kind baseline plus a priority boost. This is the 80% win that the benchmark predicts.

**Explicitly deferred** to a follow-up plan (see §"Future"):

- `content_weight` (line-shape diffing of pane state) — needs a separate decision on where pane snapshots come from. Sensor doesn't `capture-pane` today, and adding that to every event triples Sensor work. The right resolution deserves its own design pass.
- Compactor-trigger replacement — the byte-count trigger works fine in practice; "principled, not brittle" is not a good enough reason to change it now.
- Multi-source watchers (files / MCP / sockets) — useful future work, but the scorer needs at least one real consumer (this plan) before generalising.
- Cut-point heuristics for prompt caching — the scorer might later inform when the rolling-summary is "stable enough" to anchor a cache prefix, but this is not "we invalidate the cache" (the provider does that). Out of scope.

## Why this scope, not bigger

The scorer-as-composable-primitive insight is real, but the only consumer in this plan is the bucket itself. Building the abstraction with one consumer is right-sized; building it with two before the first one ships would be over-engineering. The follow-up plan(s) prove the primitive composes by porting other consumers; this one proves the bucket benefits.

## Out of scope

- All deferred items above.
- Removing the `priority` bypass for password / `[y/N]` / REPL prompts. Those keep their immediate-tip path.
- Removing `max_wait_s` watchdog. Stays as a floor for genuinely silent workloads.
- Removing or collapsing `recent_events`. It's windowed by time (last `layer2_max_age_s`); `BucketRelease.drips` is windowed by tip cycle. Different lifecycles, both useful.
- Per-profile overrides of `kind_baseline`. Defaults only in this plan; tuning knobs come later if benchmarks show they're needed.

## Invariants to preserve

From the existing test suite, these must keep passing unchanged:

1. **Priority bypass works.** Password / `[y/N]` / REPL prompts wake the reasoner immediately. (`test_classifier.py`, `test_state.py::priority_*`.)
2. **Pane-dead is sticky.** Once `PANE_DEAD` lands, the reasoner terminates regardless of bucket state.
3. **Settling gate still debounces.** Even after the bucket tips, `wait_for_settling` collapses adjacent tips into one cycle. The bucket is the *coarse* gauge; settling is the *fine* debouncer.
4. **Snapshot stays the ground truth.** `current_observation.{visible,scrollback,pane_log}` continues to ride in the payload. The bucket release **augments**, never replaces.
5. **NOISE classification survives.** `classify_tier` keeps its `rate_hz > 10` → `NOISE` rule for high-rate ACTIVITY; only the `_HIGH` set is removed.
6. **Telemetry never crashes the loop.** `score_change` exceptions are swallowed; on failure, fall back to a default kind-baseline of 1.0 for the offending event.

## New invariants

7. **`score_change` is a pure function** at the call-site level — same inputs always produce same output. The *caller* (Sensor/State) is stateful by necessity (carries kind, payload), but the function itself has no I/O and no globals beyond the kind-baseline table.
8. **Bucket carries content.** `bucket.drip()` returns `BucketRelease | None` (truthy on tip); `BucketRelease` is a structured record of accumulated drips since the last release.
9. **`BucketRelease` is consumed on first read.** `AgentState.last_release` is a one-shot field cleared by `AgentState.consume_release()`. This prevents the same trajectory riding in successive payloads after a tip.
10. **All non-priority events route through the bucket.** No more structural HIGH bypass for `CMD_CHANGE` / `TOOL_STARTED` / `PROMPT_READY`. The scorer assigns weights; the bucket decides when those weights tip.

## Glossary

- **Drip** — one event arriving at the bucket carrying a `(score, event)` pair.
- **Tip** — bucket level reaches capacity, `max_wait_s` elapses since first non-empty drip, or a priority event forces release. Contents are released; level resets to 0.
- **Release** — the structured object emitted on tip: list of drips since last tip, in arrival order, plus aggregate weight and tip cause.
- **Consumed release** — a `BucketRelease` that has already been read into a payload. The State clears it after consumption so it doesn't ride in the next payload too.

---

## Architecture sketch

```
Sensor ──► event ──► Classifier (NOISE filter only) ──► weighted drip ─► Bucket
                                                                          │
                          ┌─ priority pattern hit? ─► force_release ──────┤
                          │   (drains accumulated drips into one release)  │
                          │                                                ▼
                                                          tip → epoch++,
                                                          state.last_release set,
                                                          interrupt.set()
                                                                          │
                                                                          ▼
                                                          wait_for_settling (300ms)
                                                                          │
                                                                          ▼
                                                          build_rich_payload:
                                                            snapshot
                                                          + recent_events
                                                          + bucket_release ◄── NEW
                                                          + action_history
                                                          + state.consume_release()
                                                                          │
                                                                          ▼
                                                                      Reasoner
```

Note on priority: priority isn't "skip the bucket." It compels the bucket to release whatever it has accumulated, plus the priority drip itself, as a single release with `cause="priority"`. That preserves the trajectory information across the priority interruption.

### `BucketRelease` shape (minimal — three fields)

```python
@dataclass(frozen=True)
class BucketRelease:
    """Structured snapshot of bucket contents at tip time.

    Travels in the rich payload alongside the snapshot — gives the reasoner
    the causal trajectory of what mattered since the last wake.

    Minimal v1 schema. Future fields (highlights, aggregate_kinds, tipped_at)
    are deferred until benchmarks show the LLM uses them.
    """
    cause: Literal["capacity", "max_wait", "priority"]
    drips: tuple[Drip, ...]   # all drips since last tip, in arrival order
    total_weight: float       # sum of drip scores

    def to_dict(self) -> dict: ...
```

```python
@dataclass(frozen=True)
class Drip:
    ts: float        # time.time() when the drip arrived
    score: float     # score_change output
    kind: str        # Event.kind.value
    payload: dict    # Event.payload (read-only via MappingProxyType)
```

### `score_change` decomposition (this plan: two channels)

```python
def score_change(event: Event) -> float:
    """Weighted importance of this event.

    v1 has two additive channels:
      - kind_baseline: per-Kind constant from _KIND_BASELINE.
        Replaces the hardcoded HIGH/LOW table.
      - priority_boost: payload-driven (sudo, [y/N]) — high enough to tip
        a freshly drained bucket on its own.

    A future revision adds content_weight (line-shape diff of pane state),
    requiring snapshot threading from Sensor to State. That's a separate
    plan; this one keeps the function's signature ready for that addition
    by accepting only the Event today and adding optional pane args later.
    """
    return _KIND_BASELINE.get(event.kind, 1.0) + _priority_boost(event.payload)
```

### `kind_baseline` table — proposed defaults

| Kind | Baseline | Rationale |
|---|---|---|
| `ACTIVITY` | 0.1 | Continuous output; near-zero so streaming workloads tip on watchdog, not weight |
| `SILENCE` | 0.5 | Pane stopped emitting — modest signal |
| `BELL` | 2.0 | Explicit programmatic notification |
| `CMD_CHANGE` | 1.5 | Command transition. Fires twice per command (shell→cmd, cmd→shell) |
| `PROMPT_READY` | 2.0 | Command finished — high-value wake moment |
| `TOOL_STARTED` | 0.5 | Co-fires with CMD_CHANGE; demoted so it doesn't double-count |
| `MODE_CHANGE` | 1.0 | tty mode flipped (rare) |
| `ALT_SCREEN_CHANGE` | 5.0 | TUI entered/exited — large state delta |
| `PATTERN_MATCH` | 3.0 | Curated regex hit (priority_boost adds more for sudo etc.) |
| `PANE_DEAD` | priority | Always tips immediately; sticky flag preserved |

**Math check (with capacity=10):**

A typical fast `ls` emits four events:
- `CMD_CHANGE` (shell→cmd): 1.5
- `TOOL_STARTED`: 0.5
- `PROMPT_READY`: 2.0
- `CMD_CHANGE` (cmd→shell): 1.5

Total = 5.5 weight. **Does not tip on its own.** Two consecutive `ls`es accumulate to 11 → tips on the second's last event. So the bucket batches roughly 1.5–2 fast commands per release. A future `content_weight` channel will further differentiate "command produced 2 lines" from "command produced 200 lines"; in v1, both score the same.

`bun install` running silently for 30 s tips on `max_wait_s` regardless of weight. A sudo prompt drips with priority_boost=10 → tips on its own. All three behaviours are what we want.

---

## Task sequence

Each task: failing test first → minimum implementation → all tests green + ruff clean → one commit. No task commits unless both `pytest -m "not e2e"` and `ruff check .` pass.

### Task 1 — `Drip` and `BucketRelease` dataclasses

**Files:**
- Create: `src/tmuxllm/bucket.py` (new module — bucket primitives separated from `state.py` so future consumers can import without state coupling)
- Create: `tests/test_bucket_release.py`

**Tests:**

1. `test_drip_is_immutable_and_carries_score_kind_payload`
2. `test_drip_payload_is_read_only`
3. `test_bucket_release_drips_are_ordered_by_arrival`
4. `test_bucket_release_total_weight_sums_drip_scores`
5. `test_bucket_release_serialises_to_dict_for_payload`
6. `test_bucket_release_to_dict_preserves_drip_payload_keys`

**Implementation:** `Drip`, `BucketRelease`, `BucketRelease.to_dict()`. No bucket-tipping logic — pure data shape.

**Gate:** 6 tests green.

### Task 2 — `score_change` with kind baselines + priority boost

**Files:**
- Modify: `src/tmuxllm/bucket.py` (add `score_change`, `_KIND_BASELINE`, `_priority_boost`)
- Create: `tests/test_score_change.py`

**Tests:**

1. `test_score_change_uses_kind_baseline_for_known_kinds`
2. `test_score_change_unknown_kind_falls_back_to_default_1`
3. `test_score_change_priority_boost_adds_to_kind_baseline`
4. `test_score_change_priority_total_exceeds_default_capacity_10` — proves a single sudo-pattern hit tips a fresh bucket
5. `test_score_change_no_payload_priority_means_no_boost`
6. `test_score_change_is_pure` — same input → same output across 100 calls
7. `test_score_change_swallows_malformed_payload` — non-dict payload doesn't crash, returns kind_baseline only

**Gate:** 7 tests green.

### Task 3 — `ShishiOdoshiBucket` carries `Drip`s, emits `BucketRelease`

**Files:**
- Modify: `src/tmuxllm/state.py` (extend `ShishiOdoshiBucket`)
- Modify: `tests/test_bucket.py`

**Behaviour change:**

- `drip` and `poll` change return type from `bool` to `BucketRelease | None` (None = no tip; release = tipped, here's what was in it).
- New method `force_release(now_mono, *, cause)` for the priority-bypass path: drains all accumulated drips plus the triggering one into a single release with `cause="priority"`.
- Existing `drain` helper stays internal (called by `_check_tip`).

**Tests** (extending existing 9):

1. `test_drip_records_event_and_score`
2. `test_tip_returns_release_with_all_drips_since_last_tip`
3. `test_tip_release_cause_capacity_when_level_reaches_capacity`
4. `test_tip_release_cause_max_wait_when_watchdog_fires`
5. `test_force_release_drains_drips_with_cause_priority`
6. `test_drain_clears_drips_to_empty`
7. `test_consecutive_tips_do_not_carry_drips_across`
8. `test_drips_in_release_preserve_arrival_order`
9. Update each of the 9 existing bucket tests for the new return type (`bool` → `is not None`).

**Gate:** all 9 existing tests still pass after signature update; 8 new ones green.

### Task 4 — `AgentState.push` routes everything through the bucket; `consume_release()` lifecycle

**Files:**
- Modify: `src/tmuxllm/state.py` (`push`, `_tip`, `tick`; add `last_release` and `consume_release`)
- Modify: `src/tmuxllm/classifier.py` (delete `_HIGH` set; `classify_tier` returns NOISE for `rate_hz > 10`, otherwise the kind-baseline machinery in `score_change` decides)
- Modify: `tests/test_state.py`
- Modify: `tests/test_classifier.py`

**Behaviour change:**

```python
@dataclass
class AgentState:
    ...
    last_release: BucketRelease | None = None  # NEW

    def push(self, ev: Event) -> None:
        if classify_tier(ev.kind, ev.payload) is Tier.NOISE:
            return
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append((time.monotonic(), ev))
        if self.on_push is not None:
            with contextlib.suppress(Exception):
                self.on_push(ev)
        if ev.kind is Kind.PANE_DEAD:
            self.pane_dead = True

        score = score_change(ev)
        now_mono = time.monotonic()

        if ev.payload.get("priority"):
            self.priority.set()
            release = self.bucket.force_release(now_mono, cause="priority")
            self._tip(release)
            return

        release = self.bucket.drip(Drip(...), now_mono)
        if release is not None:
            self._tip(release)

    def _tip(self, release: BucketRelease) -> None:
        self.last_release = release
        self.epoch += 1
        self.interrupt.set()

    def consume_release(self) -> BucketRelease | None:
        """Return last_release and clear it. One-shot — successive payloads
        after a single tip get None unless another tip occurs."""
        r, self.last_release = self.last_release, None
        return r

    def tick(self, now_mono: float | None = None) -> bool:
        mono = time.monotonic() if now_mono is None else now_mono
        release = self.bucket.poll(mono)
        if release is not None:
            self._tip(release)
            return True
        return False
```

**Tests** (this is the largest test surface — list pre-counted to honour the "test impact" review concern):

New tests:
1. `test_push_high_kinds_no_longer_bypass_bucket` — CMD_CHANGE alone does NOT tip a fresh bucket
2. `test_push_priority_payload_force_releases_bucket`
3. `test_push_pane_dead_sets_sticky_flag_and_routes_through_bucket_with_priority`
4. `test_consume_release_returns_and_clears`
5. `test_consume_release_returns_none_after_consumption`
6. `test_two_tips_in_a_row_each_consumed_separately`
7. `test_classify_tier_returns_noise_for_high_rate_activity`
8. `test_classify_tier_no_longer_returns_high` — sanity: `_HIGH` is gone

Updates required to existing tests (counted: ~20):
- `test_state.py::test_push_high_tips` family (~6 tests) — adapt to "single HIGH push doesn't tip until accumulated weight reaches capacity"
- `test_state.py::test_push_priority_*` (~3 tests) — verify priority still tips immediately, but now via `force_release` path
- `test_state.py::test_evict_*` — no change expected
- `test_classifier.py::test_classify_*` (~8 tests) — drop the "kind X returns HIGH" assertions; keep NOISE rule
- `test_pipeline.py::test_pipeline_routes_high_to_reasoner_immediately` — adapt
- `test_pipeline.py::test_pipeline_*` (~3 tests) — adapt

**Gate:** all old tests pass after updates; 8 new tests green; `ruff check` clean.

### Task 5 — Payload integration with consume_release lifecycle

**Files:**
- Modify: `src/tmuxllm/payload.py` (add `bucket_release` field via `state.consume_release()`)
- Modify: `src/tmuxllm/agent.py` (system prompt update)
- Modify: `tests/test_payload.py`
- Modify: `tests/test_agent.py`

**Schema addition to payload:**

```python
release = state.consume_release()
if release is not None:
    payload["bucket_release"] = release.to_dict()
# else: field omitted entirely — "None" not serialised
```

**Lifecycle invariant** (Task 4 enforces; Task 5 verifies):
- Tip occurs → `state.last_release = <release>`
- Reasoner cycle 1 builds payload → `consume_release()` returns the release, sets `last_release = None`. Payload includes `bucket_release`.
- Reasoner cycle 2 (if no new tip yet) → `consume_release()` returns None. Payload omits `bucket_release`.

**System-prompt update** (~150 chars): add a paragraph documenting the new field — that it accompanies (does not replace) `current_observation`, and that drips are in arrival order so the LLM can read top-to-bottom as a timeline.

**Tests:**

1. `test_payload_includes_bucket_release_when_state_has_one`
2. `test_payload_omits_bucket_release_after_consumption`
3. `test_payload_bucket_release_drips_are_chronological`
4. `test_payload_bucket_release_cause_serialises_as_string`
5. `test_default_system_prompt_describes_bucket_release` (in `test_agent.py`)

**Gate:** 5 tests green; lifecycle test demonstrates one-shot consumption end-to-end.

### Task 6 — SessionLogger persists `bucket_release` records

**Files:**
- Modify: `src/tmuxllm/replay.py` (add `log_bucket_release`)
- Modify: `src/tmuxllm/state.py` (call `session_logger.log_bucket_release(release)` in `_tip`)
- Modify: `tests/test_replay.py`

**Why:** existing `event` / `decision` / `dispatch` / `llm_call` records don't capture *why* the reasoner woke. With `bucket_release` recorded, the tuning protocol (see appendix) can post-hoc analyse score distributions on real workloads — load-bearing for picking `_KIND_BASELINE` numbers that aren't theology.

Schema: same as the payload field, plus envelope `type: "bucket_release"`.

**Tests:**

1. `test_session_logger_writes_bucket_release_record`
2. `test_session_logger_bucket_release_schema_matches_payload`

**Gate:** 2 tests green; existing replay tests unaffected.

### Task 7 — Empirical validation against the 2026-04-28 OpenRouter benchmark

**Files:**
- Re-use harness in `/tmp/tmuxllm-bench/` (profile YAMLs already exist)

**Procedure:** run the same blog-post task with the Gemini profile, capture `--trace` output, compare against the 2026-04-28 baseline:

```
baseline (Gemini, pre-revision):
  44 LLM calls, 34 decisions
  1,314,868 input tokens, 8,125 output tokens
  136 s wall, $0.66 measured cost
  status=success
```

**Pass criteria** (all four must hold):

1. **LLM call count reduced by ≥30%** (target: ≤30 calls). The architectural prediction is 4–6× reduction in cycles by replacing structural HIGH with content-weight bucketing; 30% is conservative because settling already collapses many redundant tips today.
2. **Input tokens per decision** does not regress by more than 10%. The new `bucket_release` field adds bytes per call; net token saving must come from fewer calls, not bigger ones. A regression beyond 10% on a per-call basis means the schema is too verbose.
3. **Total cost reduction ≥20%** (target: ≤$0.53). Combines call-count and per-call effects.
4. **No quality regression.** The benchmark task is "make a blog post from <YouTube URL>". Pass = all of:
   - HTML file produced
   - Word count ≥ 800 in the blog content (not in HTML markup)
   - At least 3 named claims about the video's actual content (Stewart Brand quotes, dates, projects mentioned in the transcript) — verifiable against `transcript.txt`
   - Status reported as `success` by the agent

**If pass criteria miss:** document the gap. Do **not** adjust thresholds post-hoc to make the test pass. Two recovery paths:
- (a) If kind-baseline values look mis-set: run the §"Kind-baseline tuning protocol" appendix on three real session logs and re-set values empirically.
- (b) If the architectural assumption was wrong: write a follow-up plan describing what the data showed instead.

**Gate:** measured improvement matches prediction; if not, the plan is paused, not patched.

---

## Migration / backwards compatibility

- **Existing profiles** continue to work. No new required fields.
- **Tests outside the touched modules** keep passing. Counted: 20 existing tests in `test_state.py`, `test_classifier.py`, `test_pipeline.py` need updates (Task 4 lists them). Effort accounted for in the day estimate.
- **Session-log schema** gains a new record type; existing record types unchanged. Downstream consumers tolerating unknown types (the existing `_read_records` helper does) are unaffected.
- **System prompt** grows by ~150 chars to describe `bucket_release`. Within instruction-budget headroom (the prompt is currently ~3.7 K chars).
- **`AgentState.last_release`** is `None` by default → existing code paths that don't read it see no behavioural change.

## Future plans this work unblocks

Once `score_change` exists as a primitive and `BucketRelease` rides in payloads, three follow-ups become sensible (each its own plan):

1. **`content_weight` channel** — score events by line-shape diff between consecutive pane snapshots. Requires resolving where pane snapshots come from (Sensor on every event? State-cached? Pulled lazily?). The plan to write next.
2. **`BucketRelease` enrichment** — add `highlights` (top-K drips by score), `aggregate_kinds` (count per Kind), and `tipped_at` if benchmark data shows the LLM uses them. Decided after Task 7 measures what's missing.
3. **Multi-source watchers** — `Watcher` Protocol generalises Sensor; files, MCP streams, sockets all `score_change`-and-drip into per-source buckets. Reasoner attention selector picks the bucket nearest to tipping.

## Risks and how we'll know

| Risk | Signal | Mitigation |
|---|---|---|
| Kind-baseline numbers mis-tuned for real workloads | Task 7 misses targets | Run tuning protocol (appendix) against three session logs; reset values; rerun benchmark once |
| LLM confused by `bucket_release` schema | Decisions degrade in quality (Task 7 quality gate fails) | A/B with the field omitted; if regression confirmed, simplify schema (drop `cause`, keep `drips`) |
| Settling gate over-collapses tips → reasoner misses something | Specific test scenario: sudo prompt landing during a long settling window | Priority-pattern bypass still routes around settling (existing behaviour preserved by Task 4) |
| Test-update work in Task 4 takes longer than estimated | Day-2 status check shows Task 4 still open | The 20 tests are pre-listed; if the count is wrong, document the actual count and revise estimate before continuing |
| `last_release` race: two tips between consume calls | Subtle test failure with rapid-fire HIGH events | The asyncio loop is single-threaded; `_tip` runs to completion between coroutine yields, so the race is structurally impossible. Add an explicit test asserting "two tips before consume → second overwrites first" so the assumption is documented |

## Estimated effort

7 tasks, **5–7 days** of focused work:

- Tasks 1–3: ~1.5 days. Mostly mechanical (data shapes, scorer, bucket extension).
- Task 4: ~2 days. The architectural hinge plus 20 existing-test updates. Largest single task.
- Task 5: ~1 day. Payload + system-prompt + lifecycle tests.
- Task 6: ~0.5 days. Logger addition.
- Task 7: ~1 day. Benchmark run + analysis + (likely) one tuning-protocol pass + writeup.

The previous estimate of 3–4 days was optimistic; this revision honours the test-update count from the review.

---

## Appendix: Kind-baseline tuning protocol

The numbers in `_KIND_BASELINE` are starting values. They live as constants in `bucket.py` so they're easy to tune but documented enough to be defensible. Tuning protocol:

1. **Collect**: on each real run with `--trace --session-log`, the JSONL log captures every event push. Run three diverse workloads (e.g., blog-post, codebase-trio skill, dev-env-setup skill) for at least 5 minutes each.
2. **Extract**: for each session log, build a table of `(kind, score, did_this_drip_tip_the_bucket)` triples. The scorer in `bucket.py` is pure, so re-derivable from event data alone.
3. **Plot distributions**: per-kind score histograms across all three workloads. Look for natural separations — kinds that always cluster low (`ACTIVITY`, `TOOL_STARTED`) are confirmed-low; kinds that cluster around tip events (`PROMPT_READY`, `ALT_SCREEN_CHANGE`) are confirmed-high.
4. **Set thresholds at separations**: where two clusters separate, that's the right break point. The capacity stays at 10; only baselines move.
5. **Verify**: re-run Task 7's benchmark with revised values. If pass criteria now hold, commit the revised baselines with a one-line ADR (`docs/decisions/`) recording the data behind the choice. If still missing, the kind-baseline-only model is insufficient — the deferred `content_weight` plan needs to land.

The goal of the protocol is to make the numbers **derivable from data**, not from theology. The first round of tuning happens during Task 7; subsequent rounds are triggered by new workload classes that fall outside the original distribution.
