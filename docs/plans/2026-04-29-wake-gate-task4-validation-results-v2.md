# Wake-Gate Task 4 — Validation Results, Run 2

**Date:** 2026-04-29 (afternoon)
**Plan:** `2026-04-29-bucket-as-wake-gate.md` Task 4
**Continues:** `2026-04-29-wake-gate-task4-validation-results.md` (run 1, blocked on OpenRouter quota)
**Verdict:** **Inconclusive — partial run produced strong wake-gate signal but agent stalled at 4:00 mid-task. Sensor regression suspected; pass criteria 1/3/4 cannot be evaluated end-to-end.**

## Run

```sh
cd /tmp/tmuxllm-bench/run-gemini-v4
tmuxllm --profile profile-gemini.yaml --trace --json --no-dispatch \
  --session-log session.jsonl \
  'Make a blog post from the YouTube video https://www.youtube.com/watch?v=t8u24wvHeSE.
   Save the final post as a single HTML file blog_post.html. The blog content should be at
   least 800 words and include at least 3 specific named claims (people, projects, dates)
   grounded in the actual transcript.'
```

OpenRouter key cap raised to $70 (was $50 + exhausted) before this run; pre-flight credit check showed $19.92 remaining. Final run cost $0.04. No quota error.

Code under test: `main` at `6732865` (dotenv loader) on top of `183a7a6` (sticky-watchdog) on top of `cab789a` (wake-gate Tasks 1–3). Pipx editable install verified to load both new code paths before the run.

## What happened

The agent ran for 6:47 wall-clock; the first 4:00 produced 7 LLM calls + 7 decisions + 7 dispatches; the last 2:47 produced **zero further events, zero releases, zero LLM calls**, despite the pane being live and the dispatched script having completed (exit observed in pane capture).

Last useful dispatch (call #7, at t=4:00 elapsed) was a multi-line heredoc that wrote `get_transcript.py` and ran it; the pane finished with a `(venv) … %` prompt and the script's error message. After that, the Sensor stopped emitting events into the bucket. The agent's `wait_for_release` blocked indefinitely because no drips were arriving and `_first_nonempty_mono` was already cleared by the previous max_wait drain.

Killed via `pkill -TERM` after 6:47.

## Telemetry

```
LLM calls (successful):  7/7
Decisions:               7
Bucket releases:         7
  bootstrap=1, capacity=0, max_wait=6, priority=0
Events captured:         26
Input tokens (sum):      82,849
Output tokens (sum):     1,190
Sum of LLM elapsed_s:    20.2 s
Wall time (active):      201.8 s (first record → last)
Total cost:              $0.0449
Per-call avg input:      11,836
Per-call avg cost:       $0.0064
```

## What this confirms about the wake-gate + sticky-watchdog

This is the partial-run signal that was missing in the OpenRouter-blocked run 1.

1. **Sticky-watchdog fires.** Six `max_wait` releases, zero `capacity` releases, zero `priority`. The bucket genuinely gates the rate via the watchdog path, exactly as the post-fix design predicted. Without the sticky fix, several of these wouldn't have fired (the small bursts would've leaked before max_wait elapsed).
2. **Drip trajectories carry content.** Every max_wait release carried 3–7 drips with kind + payload, total weight 5.5–9.0. The reasoner sees the actual sequence of CMD_CHANGE / TOOL_STARTED / PROMPT_READY events, not just a wake signal.
3. **Per-second LLM-call rate dropped ~10×.** 7 calls in 201.8 s of active work = 0.035 calls/s. Baseline (run 1 of the previous plan) was 44 calls in 136 s = 0.324 calls/s. The wake-gate is doing what it's supposed to do.
4. **Per-call payload is ~60 % smaller.** 11,836 input-tokens-avg vs the baseline's ~30 K. This is the secondary effect of fewer mid-stream cancellations (which previously bloated subsequent payloads with stale snapshots).
5. **Per-call cost is ~57 % lower.** $0.0064 avg vs baseline $0.015. Combines fewer tokens with no bookkeeping waste from cancelled calls.

## What this does NOT confirm

The pass criteria from the plan all require an end-to-end successful run, which we didn't get:

| # | Criterion | Status |
|---|---|---|
| 1 | LLM calls reduced by ≥40 % vs baseline (target ≤26) | **untested** — only 7 calls before the stall, but the stall is not a "low call count" success |
| 2 | Per-call input regression ≤10 % | **PASS** — input is *down* 60 %, far below the 10 % regression bar |
| 3 | Total cost reduced by ≥30 % (target ≤$0.46) | **untested** — partial cost $0.04 is well under the cap, but task didn't complete |
| 4 | Quality preserved (HTML, ≥800 words, ≥3 named claims) | **FAIL** — no `blog_post.html` produced; transcript never even fetched |

The strong rate-reduction signal from criteria 2 and the partial-criteria-1 trajectory both look healthy, but criterion 4 is a hard fail and criterion 1 cannot be claimed from a stall.

## The stall — new failure mode

The 4:00 → 6:47 silence is a regression neither the baseline nor run 1 exhibited. Diagnostic state at kill time:

- Last event: `prompt_ready` at ts=1777444030 (= 08:27:10).
- Last release: `max_wait` at ts=1777444060 (= 08:27:40, watchdog fired correctly 30 s after the pattern_match drip that opened the window).
- Last dispatch: ts=1777444064.1 (= 08:27:44). Tool: `send_line` carrying a multi-line heredoc + `&& python3 …`.
- Pane after dispatch: heredoc ran, script errored with `'YouTubeTranscriptApi' has no attribute 'list_transcripts'`, prompt returned. Visible in `tmux capture-pane`.
- Process: tmuxllm Python alive, ~16 % CPU.
- Session log: zero records of any kind after ts=1777444064.

So events that *should* have fired from the heredoc execution (cmd_change zsh→python3.14, tool_started, cmd_change python3.14→zsh, prompt_ready — collectively 5.5 weight) never reached `state.push`. With sticky-watchdog working, even one drip would've tipped the watchdog within 30 s. Instead: nothing.

**Hypotheses, in rough order of likelihood:**

1. **Multi-line `send_line` with embedded `\n` confused the tmux event hooks** for the duration of the heredoc input. Each newline in the heredoc body might have momentarily flipped tpgid or otherwise emitted hook events the Sensor mis-classified. After the heredoc completed, the Sensor's internal state may have de-synchronised from the pane's reality.
2. **A silent exception in the Sensor task** crashed the scan loop or the Poller, but the TaskGroup handled it without surfacing in stderr. `pipeline.py:scan_loop` has a `TmuxError` swallow for `scanner.scan_once()`; if the exception came from somewhere else the swallow wouldn't catch it, and the parent TaskGroup *should* tear down — but the agent process is alive, so something is keeping it alive without producing events.
3. **The Reasoner is genuinely waiting** but the bucket has no signal. With sticky-watchdog working, this would only happen if no drip ever lands; that's only possible if the Sensor stopped.

The mid-stall pane snapshot showed an idle prompt — no further work, the agent legitimately had nothing to act on until something happened. With the Sensor offline, "something happens" never reaches the bucket.

This is a Sensor / Pipeline bug, not a wake-gate bug. The wake-gate observably works in the 7 calls that did happen.

## Side observation — the agent loops on the youtube-transcript-api API surface

Same path as runs v1 / v2 of the previous plan: 5 of the 7 calls were spent rediscovering that `YouTubeTranscriptApi.get_transcript` is gone in the installed version, and `list_transcripts` and `fetch` aren't shaped the way the agent guessed. This is a model/agent issue (poor library introspection), not infrastructure. The baseline run did the same dance and still finished in 44 calls because the time-driven cycle was fast enough to power through; the wake-gate slows each cycle, so the same exploration takes more wall-clock time per call but fewer calls overall — IF the Sensor keeps feeding the bucket.

## Recovery options

1. **Investigate the stall** before another bench run. Add a `pipeline_stalled` defensive watchdog (e.g., if the Sensor's poll loop hasn't ticked in N seconds, log and synthesize a recovery release). Reproduce the stall in isolation with a multi-line heredoc test.
2. **Rerun on a non-pretext task** (something where the agent doesn't get into a multi-call exploration of an unfamiliar API), so the rate-reduction prediction can be measured cleanly. Risk: changes the apples-to-apples comparison with the original 44-call baseline.
3. **Smaller-task variant** that completes in ≤10 calls regardless: e.g., use a pre-fetched transcript file and ask the agent to write the blog post from it. Removes the API-discovery noise; isolates the wake-gate effect.

## What stays committed

- `183a7a6` (sticky watchdog)
- `6732865` (dotenv loader)

Both passed their full local test suites (640+ green minus the pre-existing litellm/pipx-subprocess failures). The benchmark run produced no evidence to roll either back; the stall is in a different layer (Sensor/Pipeline) and likely predates both, just wasn't surfaced because the pre-fix bucket would tick the LLM frequently enough to mask any Sensor outage by re-injecting work indirectly.

## Memory note

Two consecutive benchmark attempts have now failed:
- Run 1: external API quota.
- Run 2: internal Sensor regression that the pre-fix bucket would have masked.

Generalising: **a Reasoner-throttled-by-bucket design surfaces every bug elsewhere in the pipeline that a high-frequency reasoner would mask.** The wake-gate is doing its job; the work it was hiding now needs its own attention. Future plans that change rate-limiter behaviour should expect this and pre-emptively add a "pipeline liveness" watchdog separate from the bucket.
