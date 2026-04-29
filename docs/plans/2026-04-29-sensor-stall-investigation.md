# Sensor Stall — Investigation Findings

**Date:** 2026-04-29
**Triggered by:** wake-gate Task 4 run 2 stall (`2026-04-29-wake-gate-task4-validation-results-v2.md`)
**Status:** Root-caused. Two compounding bugs. No code fix yet — proposing options.

---

## Background

The wake-gate Task 4 benchmark stalled at 4:00 elapsed. The agent dispatched a 30-line heredoc + a `python3 …` script run; the script executed and the prompt returned (verified via `tmux capture-pane`); the Sensor recorded zero events for that work; the bucket therefore never tipped; `wait_for_release` blocked forever. The user asked: what is the Sensor, what does it contribute, and why did it go silent?

## What the Sensor is

Three concurrent components in `src/tmuxllm/sensor.py`, plus the `PipelineRunner` that wires them together (`pipeline.py`):

1. **`HookListener`** — Unix-socket server. The agent installs three tmux hooks (`alert-activity`, `alert-silence`, `alert-bell`) that pipe a line to this socket whenever they fire. The listener parses lines like `activity %0` and forwards them as `Kind.ACTIVITY` (etc.) events. Push-based: zero polling overhead.
2. **`Poller`** — 100 ms cadence loop that reads `tmux display-message` for `current_command` + `alternate_on`, and `ps -o tpgid=` for the controlling-tty's foreground process group. Emits `CMD_CHANGE`, `TOOL_STARTED` (tpgid → non-shell), `PROMPT_READY` (tpgid → shell), `ALT_SCREEN_CHANGE`, and `PANE_DEAD`.
3. **`RegexScanner`** — 100 ms cadence `tmux capture-pane` followed by regex matching for time-sensitive patterns (sudo prompts, `[y/N]`, etc.). Emits `PATTERN_MATCH` with optional `priority=True` payload.

Together, these three are the **sole bridge** from tmux-pane reality into the agent's event stream. Every drip that ever lands in the bucket originated from one of them. With the wake-gate in place, no Sensor → no drips → no releases → reasoner blocks indefinitely.

## What I expected to find

A regression introduced by sticky-watchdog or the wake-gate that broke the Sensor in some specific case (a multi-line heredoc, a fast subprocess, etc.).

## What I actually found — two bugs, one decades-old in spirit

### Bug 1 — `set-hook -t <pane>` silently fails to register

The agent installs hooks via `installer.py:65`:

```python
async def install_pane_hooks(t: TmuxClient, pane: str, *, socket_path: str) -> None:
    ...
    for hook_name, kind in [("alert-activity", "activity"), ...]:
        cmd = _build_hook_cmd(...)
        await t.set_hook(pane, hook_name, cmd)
```

`tmux.py:238`:

```python
async def set_hook(self, pane: str, hook: str, command: str) -> None:
    await self._run("set-hook", "-t", pane, hook, command)
```

I tested all four scope-flag forms against tmux 3.5 (Homebrew on macOS):

| Command | Hook persisted? (verified via `show-hooks -*`) |
|---|---|
| `set-hook -g <hook> <cmd>` | **YES** — appears in `show-hooks -g` |
| `set-hook -w -t <pane> <hook> <cmd>` | NO — `show-hooks -w -t <pane>` returns empty |
| `set-hook -p -t <pane> <hook> <cmd>` | NO — same |
| **`set-hook -t <pane> <hook> <cmd>`** ← what installer uses | **NO** |

`set-hook` returns `rc=0` and emits no stderr in every case. The hook just isn't recorded.

This is consistent with tmux's documented behaviour: `set-hook` requires an explicit scope flag (`-g`, `-w`, or `-p`); without one, it tries to set the hook at "session-attached" scope, which for a detached session-id may quietly no-op.

**Net effect**: the agent's `alert-activity`, `alert-silence`, `alert-bell` hooks are silently NOT installed. Verified by checking 50+ session JSONL files — **every single one shows zero `activity`, `silence`, or `bell` events**. The HookListener has been a no-op for the entire recorded history of this project.

### Bug 2 — even global `alert-activity` doesn't fire on a single-pane detached session

I verified Bug 1 by switching to `set-hook -g` and re-running the probe. With the hook genuinely registered, I sent 5 `echo` commands into a detached session (no client), then attached a `-C` control client and sent 5 more.

```
detached events: 0
attached events: 0
```

Looking at tmux's `alerts.c`: `alert-activity` only fires if there's a client whose **current window is not** the window where activity occurred. The agent runs on a single-pane single-window detached session, so by construction this can never trigger. Even an attached client looking at the same window suppresses the alert.

This isn't a bug in tmuxllm — it's a fundamental mismatch between tmux's "monitor-activity" UX (highlight other windows you're not watching) and tmuxllm's intended use (watch *this* window programmatically).

### Bug 3 (consequence) — Poller alone is the only event source, and it's too slow

The Poller samples at 100 ms. The benchmark's stall-trigger was a `python3 /tmp/get_transcript.py` invocation that errored fast (`'YouTubeTranscriptApi' has no attribute 'list_transcripts'`). Python startup + immediate exception ≈ 80–120 ms total. If the start-of-process and the return-to-shell both fall between two Poller ticks, the snapshot's `cmd` and `tpgid` look identical before and after, and **no event is emitted**. The pane visibly changed, the LLM expected a wake-up, but the bucket received nothing.

Repro: `tests/test_sensor_heredoc_repro.py` (untracked here). 30-line heredoc + tiny python3 script — pane shows the script ran and printed output; over 6 seconds of subsequent observation, the Sensor produces **0 events**.

## Why this only became fatal now

Before the wake-gate, `wait_for_settling` returned every `settling_window_s` (300 ms by default) regardless of whether anything had happened. The reasoner made a decision per cycle even if the bucket was empty — it was time-driven, not event-driven. A missed event just meant one cycle's payload had stale data; the next cycle would compensate.

The wake-gate makes the reasoner strictly event-driven. A missed event isn't paid back later — there's no "later" until the next event lands. With Bug 3 present and Bugs 1+2 leaving the Poller as the sole source, the agent can deadlock any time it dispatches a command shorter than ~100 ms.

In retrospect, the previous benchmark runs were lucky that every command happened to take long enough for the Poller to catch it. The youtube-transcript-api API-discovery loop at 4:00 elapsed was the first short-lived dispatch in the run.

## Reproducer

`tests/test_sensor_heredoc_repro.py` (intentionally not committed yet — it's an investigation artifact, will become a proper regression test once a fix lands). It:

1. Builds a real tmux session via the existing `tmux_server`/`pane_id` fixtures.
2. Attaches a `PipelineRunner` and calls `install_pane_hooks` exactly like `agent.py` does.
3. Sends a 30-line heredoc + `python3 -c '...'` via `TmuxClient.send_keys`.
4. Watches the event stream for 6 seconds in 0.5 s buckets, also dumping the pane tail.

Output: pane shows the script ran and printed `hd-output`. Event count: 0. Repeats deterministically.

## Fix options

**1. Replace alert-activity hooks with `pipe-pane`.** tmux's `pipe-pane '<shell>'` runs a shell command for every byte the pane emits. We can pipe to a small filter that `printf`s `activity #{pane_id}\n` to the agent socket once per (debounced) burst. This is the canonical "watch pane output" mechanism in tmux and works regardless of attached/detached status or current-window. Replaces the broken hook path completely.

   Effort: ~30 lines in `installer.py` and a small filter script. Tests already exist for the HookListener side; no change there. Plus delete the now-unused alert-activity / alert-silence / alert-bell setup. No new dependency.

**2. Lower the Poller interval to 20–30 ms.** Catches more short-lived processes by sampling faster. Doesn't fix the alert-activity hook itself, but makes the Poller less likely to miss things. Trade-off: 5× more `ps` and `tmux display-message` subprocess spawns per second. On a quiet pane that's still <50/sec — fine — but it scales linearly with pane count if we ever go multi-pane.

   Effort: one-line config change. But it's a band-aid, not a fix.

**3. Add a periodic `capture-pane` content hash and emit on change.** Already polling at 100 ms in the RegexScanner; piggy-back. If the pane content's hash changes between polls, emit a synthetic `Kind.CONTENT_CHANGED` event (or reuse `ACTIVITY`). This is the "char-diff" channel the user originally mused about for the bucket weight.

   Effort: ~15 lines in RegexScanner. Catches cases that even a 20 ms Poller would miss (output that arrives between polls but produces no tpgid change — e.g. a backgrounded process printing a status line).

**4. Sensor-liveness watchdog.** Independent of the above: emit a `Kind.HEARTBEAT` drip every 60 s (or whatever) so the bucket can never go indefinitely silent regardless of what else breaks. This is defensive — it doesn't fix the underlying issue, but it bounds the worst case ("agent stalls forever") to "agent reasons about a heartbeat once a minute". The wake-gate plan flagged this risk and deferred it; today's stall is exactly the case it would have caught.

   Effort: ~5 lines in `pipeline.py:scan_loop` (alongside the existing `state.tick()` call).

### Recommended path

(1) + (4): replace hooks with pipe-pane (real fix), and add the heartbeat (defence-in-depth so we never see this class of stall again). (3) is also worth doing as part of the deferred `content_weight` work and would naturally subsume some of (1)'s coverage. (2) — skip; it doesn't address the structural problem.

## What I am NOT doing yet

No code fix in this loop. The two committed changes (`183a7a6` sticky-watchdog, `6732865` dotenv loader) stand on their own merits. The Sensor fix is a separate plan; doing it under the same conversation would mix work and obscure which change addressed which symptom.

Suggesting next-step plans:
- A small "**fix the Sensor**" plan implementing option (1) and option (4), plus a regression test based on the repro.
- After that lands, re-run the wake-gate Task 4 benchmark — this time the call-count and quality criteria should be measurable end-to-end.

## Memory note

> The Sensor's hook-based event path has been silently broken for the project's entire recorded history. Every session log under `~/.local/state/tmuxllm/` has zero ACTIVITY / SILENCE / BELL events. The agent has been running entirely on the 100 ms Poller this whole time, and "the agent feels responsive" was an illusion sustained by the time-driven reasoner cycle. The wake-gate exposed it because it removed the fallback path.

Generalising: **every "this has worked fine forever" assumption is a candidate for verification when a rate-limiter changes**. Future plans of similar shape should pre-emptively audit the upstream signals they depend on.
