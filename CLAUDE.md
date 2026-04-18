# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

---

## Project: `tmuxllm` — tmux observation loop for LLMs

A tmux-native MCP replacement. The tmux pane is the tool surface; any shell command
the LLM generates becomes a "tool" with no schema declaration. State (env, cwd,
shell history, background jobs) persists across calls.

**Single source of truth for architecture:** `docs/plans/2026-04-16-tmux-llm-observation-loop-design.md`
Read this before making structural decisions. It records ten architectural decisions
(Sensor/Classifier/Queue/Reasoner/Dispatcher, three-tier sensing, rich payload,
verify-then-act epoch CAS, layered commit gates, three-layer retention, LiteLLM
multi-provider) and the reasoning behind each one.

**Current implementation plan:** `docs/plans/2026-04-16-phase-0-mvp-implementation.md`

### Stack

- Python 3.12+ (TaskGroup, structural match, asyncio.timeout stable)
- asyncio — concurrency model for Reasoner/Dispatcher/Sensor
- LiteLLM — provider abstraction (Anthropic / OpenRouter / Ollama)
- PyYAML — capability profiles
- pytest + pytest-asyncio — TDD
- ruff — lint + format
- tmux ≥ 3.2 (for `set-hook -w`, `pane_pid`, modern format strings)

### Dev commands

```
pip install -e '.[dev]'                  # install with dev deps
pytest                                   # full suite
pytest tests/test_classifier.py -v       # single file
pytest -k "epoch_cas" -v                 # by name
pytest -m "not e2e"                      # skip e2e (real LLM)
ruff check . && ruff format --check .    # lint + format
```

### Architecture at 30k feet

```
tmux pane → Sensor → Classifier → State (log + epoch++ + interrupt)
                                     ↓
                                  Reasoner (Rich payload from 3-layer retention)
                                     ↓
                                  LiteLLM → tool-call
                                     ↓
                                  Dispatcher (epoch CAS → act on pane)
                                     ↓
                                  tmux pane (loop)
```

Five modules, one shared `AgentState` object, one asyncio event loop, one tmux
session. See the design doc §4 for module responsibilities and invariants.

### Testing conventions

- **TDD first.** Every new module starts with a failing test. Plan tasks are
  structured as (fail → verify → implement → verify → commit).
- **Pure logic (Classifier, State, Compactor, Payload):** mock nothing; test
  in-memory.
- **tmux-facing code (Sensor, Dispatcher):** spin up a real tmux server per test
  via `tmux -L <unique> -f /dev/null new-session -d`. Tear down in fixture teardown.
- **LLM-facing code (Reasoner):** fake `litellm.acompletion` via monkeypatch to an
  async generator that yields deltas on a controllable schedule. Real LLM only
  in `@pytest.mark.e2e` tests.
- **Async cancellation is a first-class concern.** Every `async def` that spawns
  work must have a test that cancels it mid-flight and verifies cleanup.

### Hot paths / performance constraints

- `agent-trigger` (hook handler): < 5 ms per invocation. Must be a bare shell
  script (`socat`/`nc` to Unix socket), **not Python**. Python startup alone
  would blow this budget.
- Sensor poll loop: 100 ms tick. Don't block the event loop inside it.
- Capture-pane on every event is wasted work — only capture when the Reasoner
  is about to build a payload.
- Regex pass debounced to 10 Hz.

### Security

LLM gets arbitrary shell access through `send_text` / `send_key`. Sandboxing (container,
dedicated tmux server, user namespace) is the deployer's responsibility, not the
library's. Plan docs and the eventual README should say so prominently.

---

## Behavioral guidelines

Biased toward caution over speed. For trivial tasks, use judgment.

### 1. Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State your assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them — don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### 2. Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

### 3. Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it — don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: every changed line should trace directly to the user's request.

### 4. Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:

```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work")
require constant clarification.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer
rewrites due to overcomplication, and clarifying questions come before
implementation rather than after mistakes.
