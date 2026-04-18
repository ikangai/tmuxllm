# tmux LLM Observation Loop — Design

**Date:** 2026-04-16
**Status:** Validated through brainstorming; pre-implementation

---

## 1. Purpose

An efficient, tmux-native observation loop that lets an LLM drive a CLI/shell through streaming observation, preemptive reasoning, and concurrent intervention. Conceptually a **replacement for MCP tool calls**: the tmux pane itself becomes the stateful tool surface. Any shell command, script, or CLI the LLM generates becomes a "tool" with no schema declaration, and state (env, cwd, shell history, background jobs) persists across calls for free.

## 2. Design summary

- **Role:** agentic driver — LLM sends commands, observes, can preempt/intervene mid-execution
- **Mode:** concurrent intervention — reasoning runs in parallel with the running tool
- **Queue:** event log + latest-state slot + interrupt flag; one monotonic epoch counter
- **Sensing:** three tiers (high / low / noise); curated regex matches as first-class high-priority
- **Payload:** Rich (snapshot + events + process info + action history + rolling summary); Anthropic prompt-cache cut at the stable prefix when available
- **Commit gate:** (α) settling-quiet + (γ) LLM-declared stability, layered
- **Race protocol:** verify-then-act (compare-and-swap on epoch)
- **Pane scope:** single-pane MVP with multi-pane-compatible internals (`pane_id` default-implicit)
- **Retention:** 3 layers (current / recent log / rolling summary); deterministic compactor, Haiku fallback when the summary bloats
- **Topology:** (Q) embedded Python library, single process, tmux hooks → Unix socket
- **Provider:** LiteLLM-based, capability-profile-driven (Anthropic / OpenRouter / Ollama / etc.)

## 3. Decision log

| # | Question | Choice | Rationale |
|---|---|---|---|
| 1 | LLM archetype | (a) agentic driver | LLM drives the session; tmux pane is the tool surface |
| 2 | Reasoning/execution interleaving | (3) concurrent intervention | Full general-purpose CLI driving including interactive flows |
| 3 | Sensing classification of content matches | (i) curated regex as first-class high | Fast, deterministic hot-path for password/confirmation/error |
| 4 | Queue topology | (B) event log + latest-state + interrupt | Minimal; epoch-oriented; accommodates tiers naturally |
| 5 | Payload richness | (3) Rich | Diff + ANSI + cursor + process tree + summary |
| 6 | Commit gate | (α) settling + (γ) LLM-declared, layered | Settling prevents noise loops; LLM judges semantic stability |
| 7 | Action race protocol | (ii) verify-then-act | Epoch CAS; optimistic; no serialization |
| 8 | Pane scope | (1) single-pane MVP, (2)-compatible internals | Start tight, pave the multi-pane path |
| 9 | Retention + compaction | 3 layers, (x) deterministic + (z) Haiku fallback | Cheap default, semantic quality when needed |
| 10 | Runtime topology + provider | (Q) embedded Python library, LiteLLM | Simplest single-process; multi-provider built-in |
| 11 | Low-tier wake-up policy | Shishi-odoshi leaky bucket + max-wait drip | Coalesce subthreshold activity into one wake; guarantee eventual tip; drain stale pending |

---

## 4. Architecture and data flow

Single Python process with five internal modules, one external dependency (a tmux session with a single pane), and one sidecar file (`pipe-pane` raw-traffic log for audit/replay).

### Modules

1. **Sensor** — subscribes to tmux hooks (`alert-activity`, `alert-silence`, `alert-bell`), polls `pane_current_command` / `tpgid` / TTY mode on a 100ms timer, and runs curated regexes over `capture-pane` output. Emits raw events. Writes the raw byte stream to `pipe-pane` for audit/replay.

2. **Classifier** — tags each raw event with a tier (high / low / noise) and a `kind`. Drops noise. Forwards `{tier, kind, ts, payload}` downstream.

3. **Queue** — the (B) structure: append-only event log (3-layer retention: current / recent log / rolling summary), single latest-state slot (logical reference, not a stored object), interrupt flag, monotonic epoch counter. Epoch bumps on every high-priority event. A background compactor (layer-2 → layer-3) runs deterministically, with Haiku fallback when the deterministic summary crosses a token budget.

4. **Reasoner** — manages LLM calls via LiteLLM. One in-flight call at a time. Watches the interrupt flag; on flip, aborts the HTTP stream and starts a new call with the updated observation. Commit decided via (α) settling-quiet + (γ) LLM-declared stability. Produces tool-call payloads.

5. **Dispatcher** — receives committed tool calls, performs the epoch check (verify-then-act), translates into `tmux send-keys` / `kill -s` / wait / terminate. On epoch mismatch, rejects and signals the Reasoner to re-reason with fresh observation.

### Data flow (one cycle)

```
tmux pane → Sensor → Classifier ──► HIGH ───────────────┐
                          │                             │
                          └─► LOW ─► Shishi-odoshi ─► TIP─► Queue (log + slot + epoch++)
                                         bucket                    ↓
                                    (leak + max-wait)         Reasoner (Rich payload from 3-layer retention)
                                                                    ↓
                                                              LiteLLM → tool-call response
                                                                    ↓
                                                              Dispatcher (epoch check → act on pane)
                                                                    ↓
                                                              tmux pane → new events → next cycle
```

HIGH-tier events tip the bucket immediately (bypass). LOW-tier events drip weight into the bucket; the bucket tips when capacity is reached, when the max-wait watchdog fires, or is drained back toward zero by the background leak. NOISE is dropped before the bucket.

### Invariants

- Every action carries the epoch it was reasoned on.
- Event log is append-only; compaction condenses, never mutates.
- HTTP abort is the only cancellation primitive needed.
- A reasoner wake (epoch bump + interrupt) happens only on a **bucket tip**. HIGH-tier events are instant tips; LOW-tier events drip and tip under the bucket rules (§5). This is the single wake predicate.

---

## 5. Event pipeline

### Sensor setup (one-time per pane)

```
tmux set-option -t $pane monitor-activity on
tmux set-option -t $pane monitor-silence 1       # 1s of quiet → alert-silence fires
tmux set-option -t $pane monitor-bell on
tmux set-hook -t $pane alert-activity "run-shell 'agent-trigger $PANE activity'"
tmux set-hook -t $pane alert-silence  "run-shell 'agent-trigger $PANE silence'"
tmux set-hook -t $pane alert-bell     "run-shell 'agent-trigger $PANE bell'"
tmux pipe-pane -t $pane -o 'cat >> ~/.tmuxmcp/$PANE.raw'   # audit/replay sidecar
```

`agent-trigger` is a small script that writes a line to the embedded library's Unix socket. Fork-exec-per-activity-event is fine up to ~100 Hz.

### Polling (100ms async timer, runs alongside hooks)

- `tmux display-message -p -t $pane '#{pane_current_command}|#{pane_tty}'`
- `ps -o tpgid=,state=,wchan= -t $pty` — `tpgid` is the prompt-ready signal (`tpgid == shell.pid` ⟹ tool done)
- Diff vs previous snapshot → synthesize `cmd_change` / `prompt_ready` / `tool_started` / `mode_change`

### Regex pass (on `alert-activity`, debounced to 10 Hz)

`capture-pane -p -t $pane` → match curated patterns → emit `pattern_match`.

Starting curated set: `Password:`, `[y/N]`, `(y/n)`, `(gdb)`, `>>>`, `error:`, `fatal:`, `Permission denied`.

### Classifier tier rules

| Event | Tier | Wake-up path |
|---|---|---|
| `cmd_change` / `prompt_ready` / `tool_started` / `mode_change` / `bell` / `pattern_match` | **high** | instant tip (epoch++, interrupt) |
| `alert-silence` | **high** | instant tip, also arms commit-gate settling |
| `pane_dead` | **high** | instant tip + sets sticky `AgentState.pane_dead`; reasoner short-circuits (§6) |
| `alert-activity` alone | **low** | drip into Shishi-odoshi bucket (see below) |
| activity > 10 Hz, cursor-only escapes, resizes | **noise** | drop before bucket |

### Shishi-odoshi bucket (low-tier coalescer)

Named after the Japanese bamboo water fountain (鹿威し, "deer scarer"): water drips in, accumulates, the tube tips with a sharp *clack* at threshold, drains, and resets. This matches how a human watches a terminal — individual small changes don't warrant attention; accumulated change does.

Without the bucket, a steady dribble of `alert-activity` events (sub-10 Hz, above the noise floor) never wakes the Reasoner: the current rule coalesces them silently. That is wrong when the changes are collectively meaningful. The bucket fixes it by accumulating weight across LOW-tier drips and tipping when any of three conditions hold.

**Algorithm (per-bucket state: `level: float`, `first_nonempty_mono: float | None`):**

```python
def drip(weight, now_mono):
    leak(now_mono)                                # passive drain since last touch
    was_empty = (level <= 0)
    level += weight
    if was_empty and level > 0:
        first_nonempty_mono = now_mono
    return check_tip(now_mono)

def poll(now_mono):                               # called on the 100ms scan tick
    leak(now_mono)
    return check_tip(now_mono)

def check_tip(now_mono):
    if level >= capacity:               return tip(now_mono)         # (1) threshold
    if level > 0 and (now_mono - first_nonempty_mono) >= max_wait_s:
                                        return tip(now_mono)         # (2) watchdog
    return False

def leak(now_mono):
    dt = now_mono - last_leak_mono
    level = max(0.0, level - leak_rate * dt)
    if level <= 0: first_nonempty_mono = None
    last_leak_mono = now_mono

def tip(now_mono):
    level = 0.0; first_nonempty_mono = None; last_leak_mono = now_mono
    return True
```

**Tip conditions (any one fires):**

1. **Threshold.** `level ≥ capacity` — a burst of weight.
2. **Max-wait watchdog.** Level has been non-zero continuously for ≥ `max_wait_s`, even if still sub-threshold. Prevents starvation under perpetual low-grade dribble.
3. *(not a tip condition, but included for completeness)* **Background leak.** Drains at `leak_rate` units/s. Sustained activity where leak ≥ fill rate produces no tip — exactly the "ignore the idle pane" case.

**Parameters and Phase-0 defaults:**

| Param | Default | Rationale |
|---|---|---|
| `capacity` | `10.0` | ~10 weight-1 drips → tip. A 5 Hz burst tips in ~2.5s (net +4/s). |
| `leak_rate` | `1.0` /s | Sustained ≤1 Hz activity stays near level 0 (idle pane tolerance). |
| `activity_weight` | `1.0` | Uniform weight for `alert-activity` events. |
| `max_wait_s` | `30.0` | Upper bound on "we have some pending weight, still haven't tipped." |

Weights are a table, not a constant — later we can add `pattern_match_soft`, `small_output_diff`, etc. with different weights. Phase-0 ships with one entry.

Bucket parameters are overridable per capability profile (see §7). A slow local model profile might raise `capacity` or `max_wait_s` to reduce wake frequency.

**Integration points:**

- The bucket lives inside `AgentState` (one per pane, same as `epoch` / `interrupt`).
- `AgentState.push(event)`:
  - HIGH tier → append, drain the bucket, epoch++, interrupt.set(). If the event's payload carries `priority=True` (e.g. the `password` pattern), also set `priority.set()` for the settling-gate bypass (see §6). Draining is required: any pending LOW weight would otherwise let the watchdog fire a redundant second wake for the same reasoning cycle. Priority is tethered to the HIGH branch because a bypass without an epoch bump would make the Dispatcher reject the decision as STALE.
  - LOW tier → append, call `bucket.drip(weight, now_mono)`; if it tips, drain, epoch++, interrupt.set().
  - NOISE → drop.
- The pipeline's existing 100ms scan loop calls `state.tick(now_mono)`, which runs `bucket.poll(now_mono)`; if it tips, epoch++, interrupt.set(). This is how the max-wait watchdog fires without a new drip.
- `AgentState.on_push`: optional `Callable[[Event], None]` invoked after a non-NOISE event lands in the log. Used by the `SessionLogger` to write structured replay records (§8 known risk #7). Errors from the callback are swallowed so telemetry can never crash the primary observation loop.

### Queue internals

```python
event_log: Deque[Event]          # ring buffer, bounded (layer-2 retention)
rolling_summary: str             # layer-3, maintained by background compactor
interrupt_flag: asyncio.Event    # set on every epoch bump
priority: asyncio.Event          # set when a priority-marked HIGH event arrives;
                                 # consumed by wait_for_settling to bypass (α)
pane_dead: bool                  # sticky; set on first PANE_DEAD event; reason_loop
                                 # terminates. Flag-based (not log-scan) so that a
                                 # post-death event burst can't evict the signal.
on_push: Callable[[Event], None] | None   # replay/observer hook invoked after
                                          # each non-NOISE push; errors suppressed
epoch: int                       # monotonic, ++ on every bucket tip
bucket: ShishiOdoshiBucket       # low-tier coalescer; see §5 above
```

The "latest-state slot" is a **logical reference**, not a stored object — "next reasoning window = (last_reasoned_epoch, current_epoch]". The Reasoner materializes the Rich payload at call-start from event log + fresh `capture-pane` + process info + rolling summary. Pre-building on every event would waste work under bursts.

---

## 6. Reasoning loop

### Rich payload structure (per call)

```
[SYSTEM]     persona + tool schema + capability profile
[LAYER 3]    rolling_summary text
[LAYER 2]    last N structured events [{ts, tier, kind, payload}, ...]
[LAYER 1]    current observation:
               epoch, trigger kind,
               pane visible (ANSI-preserved, capture-pane -p -e),
               pane scrollback (plain, -p -S -200)*,
               cursor + pane dims,
               process info (pane_current_command, fg pid, state, wchan, tpgid==shell),
               action history (last 5 tool calls with ts + epoch)
```

\* *As of 2026-04-18:* when `scrollback` is a byte-suffix of the ANSI-stripped tail of `pane_log`, the field is replaced with a `"<COMPRESSED: last N chars identical to ... pane_log>"` marker to avoid shipping ~64 KB of duplicate content per call. The raw `pane_log` stays unchanged in the payload. The default system prompt tells the LLM to read `pane_log` when it sees the marker.

When Anthropic prompt caching is available, cache-prefix cut at `[SYSTEM][LAYER 3]` (stable) vs `[LAYER 2][LAYER 1]` (churning tail). *Implementation:* `Reasoner._build_messages` (`src/tmuxllm/reasoner.py`) emits a two-block user content with `cache_control: {"type": "ephemeral"}` on the stable block when `prompt_caching=True`; the cache prefix implicitly covers TOOLS + SYSTEM + stable block. Minimum cache size (1024 tokens Sonnet/Haiku, 2048 Opus) is a silent no-op below the threshold.

### Reasoner lifecycle (asyncio)

```python
async def reason_loop():
    while not done:
        # (α) settling gate: don't start a call mid-burst.
        # Priority signal (sudo Password: etc.) bypasses the window.
        await settled(queue.interrupt_flag, settling_window_ms, priority=queue.priority)
        # PANE_DEAD short-circuit: if the pane died (Sensor set
        # queue.pane_dead), synthesise done(exit_status="error") and
        # terminate — skip the LLM call entirely so we don't send to a
        # dead pane and crash the TaskGroup (§8 known risk #5).
        if queue.pane_dead:
            synthesise_done_and_return()
        queue.interrupt_flag.clear()
        reasoning_epoch = queue.epoch
        payload = build_rich_payload()

        try:
            async for delta in llm.stream(payload):
                if queue.interrupt_flag.is_set():
                    raise CancelledByInterrupt          # aborts HTTP stream
                accumulate(delta)
            decision = finalize()
            # (γ) LLM-declared stability gate
            if decision.commit_now:
                dispatcher.submit(decision.tool_call, reasoning_epoch)
            # else: keep_watching → loop back
        except CancelledByInterrupt:
            continue                                     # back to settling gate
```

Two gates in series:

- **(α) settling** — Reasoner only *starts* a call after the interrupt flag has been unset for `settling_window_ms`, or `alert-silence` explicitly arms it. Prevents launching doomed calls mid-burst.
- **(γ) LLM declaration** — on completion, LLM response carries `commit_now: bool`. False → discard and wait for next event.

### Dispatcher (verify-then-act)

```python
def submit(tool_call, reasoning_epoch):
    if queue.epoch > reasoning_epoch:
        reasoner.signal_stale()                # → triggers re-reason
        return
    translate_and_execute(tool_call)
```

### Tool translation

- `send_text(text)` → `tmux send-keys -l -t $pane '{text}'` (`-l` literal; needed for `$`, `;`, etc.). Does NOT submit.
- `send_key(key)` → `tmux send-keys -t $pane '{key}'` (no `-l`, so tmux interprets named keys: `Enter`, `Escape`, `Up`, `Tab`, `F1`..`F12`, ...). Dispatcher validates `key` against a curated enum before forwarding.
- `send_signal(name)` → `kill -s {name} -- -{foreground_pgid}` (signals the process group, not just the pid)
- `wait(ms)` → no-op; Reasoner just loops
- `wait(until_event=kind)` → suspends Reasoner until matching event fires
- `done(summary, exit_status)` → terminates session, surfaces result to outer caller

---

## 7. Retention + multi-provider

### 3-layer retention

| Layer | Content | Owner | Bounds |
|---|---|---|---|
| 1 Current | snapshot + process info + trigger | Reasoner, built per call | n/a |
| 2 Recent log | verbatim events, last N or last T-60s | Queue (ring buffer) | `max(N_events, T_age)` |
| 3 Rolling summary | compacted older history (text) | Queue + background Compactor | token budget |

### Compaction (background task)

Fires when layer-2 evicts an event *or* total payload exceeds its token budget.

**(x) Deterministic (default):** group evicted events by `cmd_change`-span (a natural unit of work) and emit one bullet per span:

```
T-5m03s: cmd=npm   exit=0 events=127 regex_hits=[deprecation x2]
T-3m20s: cmd=pytest exit=1 events=48 regex_hits=[FAIL x3]
T-2m15s: cmd=rg    exit=0 events=2
```

Appended to `rolling_summary`. Cheap, lossless on structured fields.

**(z) Haiku fallback:** *implemented 2026-04-18.* When `rolling_summary` exceeds `haiku_fallback_trigger_chars` (profile-configurable, default 8000), `BackgroundCompactor` spawns a single in-flight `asyncio.Task` that calls the profile's `haiku_fallback_model` via LiteLLM to compress the summary in place. Runs alongside the deterministic layer; never blocks the Reasoner. Failure → `None` return from `make_haiku_summariser` → summary untouched → next tick retries (design: "keep deterministic summary growing until next attempt"). Race reconciliation: if the deterministic compactor appended to `rolling_summary` during the Haiku call, the appended tail is preserved after the compressed prefix. Stop() cancels any pending summariser task so shutdown isn't blocked by a long LLM timeout. Only the `claude-opus` profile enables Haiku by default (`anthropic/claude-haiku-4-5`); other profiles opt-in by setting `haiku_fallback_model`.

### Multi-provider via LiteLLM

```python
from litellm import acompletion
response = await acompletion(
    model=cfg.provider_model,   # anthropic/claude-opus-4-6 | openrouter/qwen-max | ollama/qwen2.5 | ...
    messages=[...], tools=[...], stream=True,
    api_base=cfg.api_base, api_key=cfg.api_key,
)
```

### Capability profiles (per-provider config)

```yaml
# config/providers/claude-opus.yaml
model: anthropic/claude-opus-4-6
context_window: 200000
tool_use_native: true
prompt_caching: true          # cache cut at [SYSTEM][LAYER 3]
settling_window_ms: 300
```

```yaml
# config/providers/qwen-local.yaml
model: ollama/qwen2.5:7b
api_base: http://localhost:11434
context_window: 8192
tool_use_native: true
prompt_caching: false
layer2_max_events: 5              # aggressive compaction for 8k window
layer2_max_age_s: 15
snapshot_scrollback_lines: 0      # no scrollback in payload
settling_window_ms: 1000          # slower inference → longer settling
# haiku_fallback_model: null      # deterministic-only (no LLM summariser)
```

The payload builder reads this profile and degrades gracefully: small local models → tighter layers, visible-only snapshot, less process detail; Claude Opus → generous history + cached stable prefix.

---

## 8. MVP scope, phased plan, known risks

### Phase 0 (MVP — prove the loop)

- (Q) embedded Python library, single pane, `pane_id = default` implicit
- Sensor: `alert-activity` / `alert-silence` / `alert-bell` hooks + 100ms poll
- Small curated regex set (`Password:`, `[y/N]`, `(gdb)`, `>>>`, `error:`, `fatal:`)
- Classifier, Queue (B), Reasoner, Dispatcher as specified
- Rich payload — **always full, no diff yet**
- ~~Deterministic compactor (x) only; Haiku fallback deferred~~ — *Phase 1:* Haiku semantic fallback implemented (2026-04-18) via `BackgroundCompactor.summariser` + `make_haiku_summariser`. Deterministic layer still primary; Haiku is opt-in per profile.
- **Anthropic-only** provider; capability infra in place, one profile populated
- Core tools: `send_text` / `send_key` / `send_signal` / `wait` / `done`

### Phase 1 (multi-provider + polish)

LiteLLM + OpenRouter + Ollama profiles; Haiku fallback; Anthropic prompt-cache cut points; diff-compressed snapshots for large payloads; token-spend telemetry.

### Phase 2 (expand scope)

Multi-pane (`pane_id` explicit, `spawn_pane` / `focus_pane` / `close_pane`); extended tools (`read_file` / `write_file` / `abort_and_retry` / `set_regex`); (P) daemon topology as optional deploy mode.

### Phase 3+ (coordination & durability)

Multi-agent coordinator; session persistence/resume; hook-script message bus (R) for polyglot consumers; structured replay mode.

### Known risks / open details

- ~~**60-fps progress bars**~~ — *addressed 2026-04-18 (commit 029dbd0):* `ActivityRateTracker` (per-pane sliding window, configurable window_s=1.0) records every `alert-activity` arrival. `PipelineRunner._ingest_hook` stamps `rate_hz` into ACTIVITY payloads before classification; the existing `rate > 10 → NOISE` rule in `classify_tier` now fires on sustained high-rate output (progress bars, `top`, `watch`), dropping the drips before they reach the bucket.
- ~~**Named keys for TUIs**~~ — *addressed 2026-04-18:* split into `send_text(text)` + `send_key(key)`; curated enum of 28 tmux key names (`Enter`, `Escape`, arrows, `Tab`, `PageUp`/`Down`, `Home`/`End`, `IC`/`DC`, `F1`-`F12`); dispatcher validates against the enum. System prompt instructs the LLM to pair `send_text` + `send_key('Enter')` for shell submission.
- **Modifier combos excluded from `send_key`** — Phase-0 `NAMED_KEYS` intentionally omits `C-x` / `M-x` style combos. `SIGINT` is routed through `send_signal`; other combos (`C-l` redraw, `C-u` clear-line, `C-w` delete-word) are currently unreachable. If a real TUI workload needs them, widen the enum or add a `send_combo` tool.
- ~~**Fast password echo (sudo)**~~ — *addressed 2026-04-18:* `Pattern` gains an optional `priority: bool` bit; the `password` pattern sets it. `PatternHit.priority` flows into the `PATTERN_MATCH` event payload, which sets `AgentState.priority` (an `asyncio.Event`). `wait_for_settling` accepts an optional `priority` arg that races against `interrupt.wait()` inside the settling window; any priority signal (set at entry or raised mid-wait) returns immediately with both flags cleared, bypassing the (α) gate.
- ~~**Malformed tool-calls from small local models**~~ — *addressed 2026-04-18:* `Reasoner.max_parser_retries` (default 1) wraps the stream-consume loop. When `llm.py`'s LiteLLM adapter falls back to `{"_raw": <bytes>}` on JSON parse failure, the reasoner appends an assistant-turn describing the malformed call + a user-turn asking for a valid retry, and re-streams. Retries reuse the same watch-interrupt task so an event landing mid-retry abandons the cycle. Exhausted retries degrade to `observe` with a diagnostic note (no garbage reaches the Dispatcher).
- ~~**Pane death**~~ — *addressed 2026-04-18:* Poller catches `TmuxError` on both startup (`pane_tty`) and the per-iteration `current_command` call, emits a one-shot `PANE_DEAD` event (HIGH tier, `payload={"pane": ...}`) and returns. Pipeline's scan loop suppresses `TmuxError` from `capture-pane` so the TaskGroup doesn't crash before PANE_DEAD propagates. `AgentState.push` sets a sticky `state.pane_dead` flag on PANE_DEAD (flag rather than log-scan so a post-death event burst cannot evict the signal out of the bounded event log). `reason_loop` checks the flag **after** (α) settling and **before** the LLM call, synthesises `done(exit_status="error", summary="pane died before task completion")`, and returns unconditionally (even if `terminate_on_done=False`). Post-settling placement avoids a wasted LLM round-trip on a dead pane + a send_text TmuxError that would crash the TaskGroup via agent.handle.
- ~~**Security**~~ — *addressed 2026-04-18:* README §Security expanded into threat model + concrete-vector list (file exfil, creds, outbound net, persistence, pane-output prompt injection, secrets in provider logs), mitigation order (VM > container > fresh user > scratch dir), explicit don'ts, and a "what the library enforces" list of ergonomic safeguards (socket 0o600, pane-log 0o600, `send_key` enum, signal targeting `tpgid`, parser retry). Sandboxing remains the deployer's job per design; `tmuxllm` pre-chmods the pane log (0o600) so it isn't world-readable under a default 0022 umask.
- ~~**True replay**~~ — *addressed 2026-04-18:* new `SessionLogger` in `src/tmuxllm/replay.py` writes a JSONL log with three record types — `event` (hooked via `AgentState.on_push`), `decision` (hooked in `agent.handle` before dispatch), and `dispatch` (hooked after, carrying the `DispatchResult`). File hardened 0o600 via `O_CREAT|O_EXCL|O_NOFOLLOW` + `fchmod`, per-record `flush()` so crashes don't lose the trail, error-swallowing constructor/write/close so telemetry never crashes the agent (failed setup falls back to disabled with a stderr note). Default path under `$XDG_STATE_HOME/tmuxllm/` (falls back to `~/.local/state/tmuxllm/`) — state, not cache, because the log contains pane-echoed secrets and shouldn't live in reproducible-cache territory. `AgentConfig.session_log_path` pins, `AgentConfig.session_log_enabled=False` disables; CLI surfaces `--session-log PATH` / `--no-session-log`. Raw LLM streaming I/O is intentionally not logged — deltas are noisy and the `decision` record already captures what the model chose. A full replay harness (reconstructing the event loop from the log) remains Phase-3+.

### Recommended build order

1. Sensor + Classifier + Queue (prove the event pipeline with a stub Reasoner that just logs)
2. Reasoner sync-only (one call per event, no cancel, no gates) — prove payload works end-to-end with Claude
3. Add HTTP cancel + (α) + (γ) gates
4. Add Dispatcher + verify-then-act
5. E2E test: `npm install && npm test`, with a deliberately injected failure
6. Phase 1: LiteLLM + Haiku fallback

---

## 9. Next step

Ready to set up for implementation. See §8 "recommended build order" as the execution sequence.

---

## Changelog

- **2026-04-18** — Added decision 11 (low-tier wake-up policy: Shishi-odoshi leaky bucket + max-wait). Inline edits to §3 decision log, §4 data flow + invariants, §5 classifier tier table, §5 new "Shishi-odoshi bucket" subsection, §5 queue internals. Rationale: the prior "`alert-activity` alone → coalesce (low)" rule silently dropped wake-ups for subthreshold streams of meaningful change. The bucket gives that coalescence explicit, tunable semantics with a starvation guarantee.
- **2026-04-18** — Implemented adaptive throttling (§8 known risk #1) via `ActivityRateTracker` — per-pane sliding-window `rate_hz` now stamped on ACTIVITY events so the classifier's existing `> 10 Hz → NOISE` rule actually fires.
- **2026-04-18** — Split `send_keys` tool into `send_text(text)` + `send_key(key)` (§6 tool translation, §8 known risk #2). Dispatcher validates `key` against a curated enum of 28 tmux key names. Old trailing-`\r`→Enter hack removed from `TmuxPaneExecutor`; submission is now explicit via `send_key('Enter')`.
- **2026-04-18** — Fast password-echo priority path (§8 known risk #3). `Pattern` gains a `priority` field; `password` pattern marked priority. Sensor forwards the bit into PATTERN_MATCH payloads. `AgentState` gains a `priority: asyncio.Event` that's set whenever a HIGH-tier push carries `payload["priority"]=True`. `wait_for_settling` accepts an optional `priority` arg that races the wait and bypasses settling when the flag is set. Reasoner passes `state.priority` on every call.
- **2026-04-18** — Malformed tool-call parser retry (§8 known risk #4). `Reasoner.max_parser_retries` (default 1) + helpers `_consume_stream` / `_is_malformed` / `_retry_messages` / `_finalize`. When the LLM emits unparseable tool-args JSON (observed on small local models via OpenAI-dialect providers), the reasoner re-asks once with an assistant+user turn describing the malformed call; exhausted retries degrade to `observe`. Cancellable path keeps the same watch-interrupt across retry attempts.
- **2026-04-18** — Pane-death handling (§8 known risk #5). Poller catches `TmuxError` (both on startup and per-iteration) and emits a one-shot `PANE_DEAD` event before exiting. Pipeline's scan loop suppresses `TmuxError` from `capture-pane` to keep the TaskGroup alive until the reasoner terminates. `AgentState.pane_dead` is a sticky flag set on PANE_DEAD push (eviction-safe); `reason_loop` checks it after settling and before the LLM call, synthesising `done(exit_status="error")` and returning unconditionally.
- **2026-04-18** — Security documentation (§8 known risk #6). Expanded README §Security with a real threat model (what an untrusted LLM can do as your user), less-obvious vectors (pane-output prompt injection, secrets reaching provider logs, audit-log permissions), mitigation ladder (VM > container > fresh user > scratch dir), and a list of library-enforced safeguards. Code-level hardening: `TmuxClient.ensure_pane_log` now pre-chmods the pane log to 0o600 so it isn't world-readable under a default 0022 umask, and tightens stale existing logs on reuse.
- **2026-04-18** — True replay (§8 known risk #7). New `src/tmuxllm/replay.py` with `SessionLogger` — JSONL log of events, decisions, and dispatch results with envelope `{ts, type, data}`. Integrated via `AgentState.on_push` callback and wrapped `agent.handle`. Default-on with auto-generated path under `~/.cache/tmuxllm/`; CLI adds `--session-log PATH` (pin) and `--no-session-log` (disable). Same symlink-refusing creation pattern as the pane log (O_CREAT|O_EXCL|O_NOFOLLOW + fchmod). Telemetry paths swallow exceptions — a misbehaving logger cannot crash the primary loop.
- **2026-04-18 (Phase 1)** — Haiku semantic-compaction fallback (§7 (z), previously deferred). `BackgroundCompactor` gains an optional `summariser: Summariser | None` + `summariser_trigger_chars` (default 8000); when `rolling_summary` outgrows the trigger, a single background `asyncio.Task` runs the summariser. `make_haiku_summariser` factory wraps `litellm.acompletion` with a terse system prompt, failure-tolerant (returns `None` on any error). Race-reconciling: if the deterministic compactor appended during the Haiku call, the tail survives. `stop()` cancels any pending task so shutdown isn't blocked by a long LLM timeout. Wired through `Profile.haiku_fallback_model` + `haiku_fallback_trigger_chars`; `claude-opus` profile enables it by default.
- **2026-04-18 (Phase 1)** — Anthropic prompt-cache cut points (§6). `Reasoner.prompt_caching: bool` toggles the message shape. Off (default): legacy `[system, user=json.dumps(obs)]`. On: user content is a *list* of two text blocks — a stable block `{"goal", "rolling_summary"}` marked `cache_control: {"type": "ephemeral"}` + a churning block (`recent_events` / `current_observation` / `action_history`). Each block is self-describing JSON. (`goal` is added to the stable cut beyond strict LAYER 3 because it's a session-lifetime constant and belongs cached; the design doc's §6 cut of "[SYSTEM][LAYER 3]" mapped naturally.) Parser-retry appends plain-string messages after the initial user block; mixing string and list-of-blocks content across messages is legal per Anthropic's API. Only Anthropic-dialect profiles should enable this (README §Providers); `claude-opus` is the only shipped profile with it on.
- **2026-04-18 (Phase 1)** — Diff-compressed snapshots for large payloads. `scrollback` (rendered plain text from `capture-pane`) and `pane_log` (raw pipe-pane bytestream — carries ANSI escapes, `\r`, cursor-control sequences) represent the same pane output at different fidelities. New `compress_scrollback_against_pane_log` in `payload.py` first normalises the pane_log tail via `_strip_pane_log_for_compare` (ANSI + CR stripper; not a full terminal emulator, just enough to make the two representations comparable); if the normalised tail ends with scrollback verbatim AND the overlap ≥ 256 chars, scrollback is replaced with a `"<COMPRESSED: last N chars identical to the ANSI-stripped tail of current_observation.pane_log>"` marker. Up to ~64 KB of duplicate bytes per call eliminated; the LLM still sees the content via the raw `pane_log` (kept unchanged for TUI-recovery). Conservative by design: strict byte-suffix match on normalised pane_log, minimum overlap of 256 chars, passthrough on any ambiguity. `build_rich_payload(compress_snapshots=True)` is the default; set False for debugging. Default system prompt references the `<COMPRESSED:` marker convention so the model knows to read `pane_log` when it sees the marker. Future work: analogous `visible` vs ANSI-stripped `scrollback` compression (another 2-4 KB per call).
