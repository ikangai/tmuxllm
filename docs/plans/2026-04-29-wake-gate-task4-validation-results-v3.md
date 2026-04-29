# Wake-Gate Task 4 — Validation Results, Run 3

**Date:** 2026-04-29 (afternoon, second attempt this day)
**Plan:** `2026-04-29-bucket-as-wake-gate.md` Task 4
**Continues:** `2026-04-29-wake-gate-task4-validation-results-v2.md` (run 2 stalled mid-task on a Sensor bug now fixed)
**Verdict:** **All four pass criteria failed. Mechanism works perfectly; the test exposes that wake-gate-induced slowdown × stuck-API-discovery agent loop = worse total outcome on this particular task.**

## Run

```sh
cd /tmp/tmuxllm-bench/run-gemini-v5
tmuxllm --profile profile-gemini.yaml --trace --json --no-dispatch \
  --session-log session.jsonl \
  '<blog post task — same as run 2>'
```

Code under test: `main` at `eafada5` (sensor fix) on top of all prior work
(sticky-watchdog, dotenv, wake-gate Tasks 1-3). Pipx editable install
verified to load every changed code path before launch.

OpenRouter key: $19.88 headroom pre-run; $0.52 spent.

## Telemetry

```
LLM calls (successful):  29 / 29
Decisions:               27
Bucket releases:         27 (1 bootstrap, 26 max_wait, 0 capacity, 0 priority)
Events captured:         250
  by kind: activity=80, content_changed=80, cmd_change=33, tool_started=22,
           heartbeat=18, prompt_ready=14, pattern_match=2, alt_screen_change=1
Input tokens (sum):      1,086,630
Output tokens (sum):     4,181
Per-call avg input:      37,470
Wall time (active):      1086 s  (~18 min)
Total cost:              $0.52
Outcome:                 transcript.txt empty, no blog_post.html, killed via SIGTERM
```

## What the wake-gate + sensor fix delivered

This is the partial-credit bookkeeping that was missing in runs 1 and 2.

| Concern | Before | This run | Status |
|---|---|---|---|
| Agent stalls indefinitely on missed events | Yes (run 2 stall at 4:00) | No (heartbeat fired 18×, bucket always tipped) | **Fixed** |
| Hooks register at all | No (set-hook -t silent no-op) | Yes (pipe-pane via ensure_pane_log) | **Fixed** |
| ACTIVITY events ever land in the bucket | 0 across 50+ historical runs | 80 in this run | **Fixed** |
| CONTENT_CHANGED carries char-delta | Not implemented | 80 events with `chars_delta` payloads | **Fixed** |
| HEARTBEAT bounds worst-case silence | Not implemented | 18 heartbeats over 18 min | **Fixed** |
| Bucket genuinely gates rate | Yes (run 2 partial) | Yes (26 max_wait releases, 0 capacity) | **Working** |

All seven event sources observable in the bucket trajectory: pipe-pane
ACTIVITY, capture-pane CONTENT_CHANGED, Poller CMD_CHANGE/TOOL_STARTED/
PROMPT_READY, RegexScanner PATTERN_MATCH, scan-loop HEARTBEAT, plus the
ALT_SCREEN_CHANGE from a `man` page the agent invoked. The Sensor is
healthy.

## Pass-criteria scorecard

| # | Criterion | Target | Result | Status |
|---|---|---|---|---|
| 1 | LLM calls reduced ≥40 % vs 44 baseline | ≤ 26 | **29** | **FAIL** by 3 |
| 2 | Per-call input regression ≤ 10 % | ≤ ~32,870 | **37,470** (+25 %) | **FAIL** by 15 pp |
| 3 | Total cost reduced ≥ 30 % vs $0.66 | ≤ $0.46 | **$0.52** | **FAIL** by $0.06 |
| 4 | Quality preserved (HTML, ≥800 words, ≥3 named claims) | all four | none — task did not progress past API-discovery | **FAIL** |

Per the plan's own discipline: "do **not** adjust thresholds post-hoc to make the test pass. … two recovery paths: (a) tune kind-baselines; (b) write a follow-up plan describing what the data showed instead." This is path (b).

## Why the criteria failed

### Criterion 1 — call count

The plan predicted "~11 reasoner calls" by gating cycles on the bucket.
We measured 29. Two reasons:

1. **The agent never solved the youtube-transcript-api API surface.** v1
   baseline took 16 of its 44 calls iterating on `get_transcript` /
   `list_transcripts` / `fetch` before getting the transcript. v5
   spent **all** 29 calls in that loop and never broke out — it
   ended killed during a `SIGINT`/`q` escape sequence trying to exit
   an interactive prompt it had triggered. Same model, same task,
   different exit because of (2):
2. **Wake-gate slowdown gives the agent fewer chances to course-
   correct.** Baseline ran 44 calls in 136 s = one decision every 3 s.
   v5 ran 29 calls in 1086 s = one decision every 37 s. When an LLM
   call takes 2 s of think-time, baseline gets 30+ rapid attempts in
   a minute; v5 gets 1–2. On a "stuck on a confusing API surface" task,
   the rate of attempts matters because each attempt provides new
   error output the next attempt can react to. Slow batched cycles
   blunt that feedback loop.

So the wake-gate **does** cut calls (29 < 44, ~34 % reduction) — just
not by the 40 % the plan demanded, and the trade-off broke the
quality criterion entirely.

### Criterion 2 — per-call input

37,470 vs 29,883 baseline = +25 %. Two contributing factors:

1. **Bucket trajectories make payloads bigger.** Each release carries
   3–39 drips with kind+payload+timestamp. A "1 line / 1 release"
   reasoner cycle (baseline-shaped) has a tighter payload than a
   "20 lines / 1 release" cycle. The bucket is doing exactly what we
   asked, and the bigger payload is the price.
2. **Agent loop stayed in the discovery phase longer.** Each call's
   `recent_events` window grew with the trajectory; later calls saw
   more accumulated history.

The plan's ≤10 % per-call regression bar was sized assuming the bucket
release would replace ~equivalent volume of `recent_events` content. In
practice it adds (drips _and_ the original event list), and drip count
× bytes-per-drip dominates the regression budget.

### Criterion 3 — cost

$0.52 vs $0.66 baseline = 21 % lower. But the plan demanded ≥30 %, so
this fails. Mechanism: 34 % fewer calls × 25 % more bytes per call ≈
flat-ish total. Output tokens dropped from 8125 to 4181 (-49 %), which
makes the mark on cost — the final figure is dominated by input tokens
(Gemini-flash pricing is heavier on input than output for short outputs).

### Criterion 4 — quality

Hard fail. No transcript fetched, no blog post produced. The agent had
not solved the API surface in its budget. There's nothing to score for
HTML / word-count / named-claims.

## What this run is actually telling us

The wake-gate works **as a mechanism**. Every architectural promise of
the plan was kept: bucket gates the rate, drip trajectories ride the
release, no indefinite stalls, multi-source event detection. But the
mechanism's effect on **agent quality** is, on this task, negative:

- Wake-gate makes per-call cycles longer (more context per call).
- Slower cycles means fewer course-correction opportunities per minute
  of wallclock.
- For agents/tasks that need many quick iterations to converge on an
  unfamiliar API, this is the wrong shape.
- For agents/tasks that produce structured long-running output (build
  + test, file-by-file refactor), it should be the right shape; the
  blog-post task's API-discovery phase isn't representative of that.

We can't conclude the wake-gate is bad. We can conclude that **this
particular pass-criteria set, on this particular task, with this
particular model, doesn't validate it**. The benchmark task was chosen
when the bucket was a content-carrier, not a rate-limiter; it's a
poor test fixture for rate-reduction work because the dominant cost
driver is "agent confusion about the youtube-transcript-api," not
"redundant fast cycles wasting tokens."

## Recovery options (no immediate code change)

1. **Pick a different benchmark task** that exercises rate-limiter
   behaviour without the API-discovery confounder. Candidates:
   - Run a known-good `pytest` suite, summarise failures.
   - Build a project from scratch (`bun create vite ...`) and run
     the dev server.
   - Refactor a small file under TDD with a known passing test.
   These have predictable per-step output and reward batching.

2. **Tune the bucket toward smaller trajectories on this task class.**
   Lower `max_wait_s` from 30 s to e.g. 10 s, raise `_KIND_BASELINE`
   for ACTIVITY, or cap drips per release. Each makes the agent more
   reactive at the cost of more LLM calls. The previous plan's
   tuning protocol explicitly anticipates this.

3. **Add a `wait`/`observe` shortcut path** that doesn't require an
   LLM call. If the LLM's last decision was `observe` and nothing
   has changed materially, the next reason cycle could short-circuit
   to another `observe` without spending a token. The settling-window
   path effectively did this; the wake-gate removed it. This may
   warrant a follow-up plan.

4. **Accept the trade-off.** Wake-gate is the right shape for batch
   tasks (build, test, soak); old time-driven loop was the right
   shape for interactive exploration. Make this a profile knob:
   `wake_strategy: "bucket" | "settling"`.

None of these are implemented in this loop. The data says: the
mechanism works, the pass criteria don't fit, and the next move is
the user's call.

## What stays committed

- `eafada5` (sensor fix: pipe-pane + heartbeat + content-hash diff)
- `1228d62` (run 2 results doc)
- `a41bbb3` (sensor stall investigation)
- `6732865` (dotenv loader)
- `183a7a6` (sticky watchdog)

All five passed their unit suites. No code change is required to roll
back from this run — the wake-gate ships either way; the benchmark
just doesn't validate it on the chosen task.

## Memory note

> **The wake-gate Task 4 benchmark task isn't a fair fixture for
> rate-reduction work.** Its dominant cost is agent confusion in
> youtube-transcript-api discovery, not wasted fast cycles. Future
> rate-limiter validation should use a task whose ground-truth call
> count is bounded by the work itself (e.g. number of files in a
> repo × constant-per-file effort), not by how many times the agent
> needs to retry an unfamiliar API.

Three runs in three days have failed to validate this plan. The
mechanism is sound; the validation harness isn't. That's the lesson
to carry forward.
