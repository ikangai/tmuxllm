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

### Multi-agent IPC patterns

tmuxllm doesn't ship a multi-agent runtime — but two `tmuxllm` processes
sharing a filesystem give you exactly that, with Unix IPC as the channel.
Each pane has its own LLM reasoner; coordination is whatever the shell
already exposes.

**Constraint:** tmuxllm's tool surface is the shell, so IPC primitives
must be shell-callable to stay in scope. Partition:

| Shell-native (free) | Needs a wrapper |
|---|---|
| signals (`kill -USR1`) | POSIX message queues (`mq_open`) |
| named pipes (`mkfifo`) | POSIX shared memory (`shm_open`) |
| regular files (`tail -f`) | `mmap` |
| TCP / UDS via `socat` / `nc` | semaphores |

Wrapper-only primitives mean smuggling a library into the "shell is the
tool" model — only worth it when the primitive unlocks a capability
shell-native ones can't (priority queues, lock-free shared state). If we
do, ship a thin CLI helper (e.g. `tmuxllm-mq`) so the LLM still calls
shell, not Python.

Pattern selection by scale:

- **2 peers, conversational** → FIFO (turn signal) + files (artifact).
  Blocking `cat <fifo>` gives natural backpressure; tmuxllm's settling
  gates wake the reasoner on arrival.
- **N agents, task dispatch** → POSIX message queue with helper CLI.
- **N agents, shared state** → SQLite or mmap-backed file (concurrent
  readers, transactional writes, shell-callable via `sqlite3`).
- **Cross-host** → TCP loopback, or a real broker (NATS, Redis).

**Canonical demo: editor / author.** Two `tmuxllm --json` processes,
`manuscript.md` + `feedback.md` as artifacts, two FIFOs (`au2ed` /
`ed2au`) as turn signals. Author drafts → signals → blocks. Editor reads
draft → writes feedback or `APPROVED` → signals. Both agents have their
own LLM reasoner with their own persona/system prompt. The setup needs
no tmuxllm code changes — it's just shell:

```sh
mkdir /tmp/scenario
mkfifo /tmp/scenario/au2ed /tmp/scenario/ed2au
touch /tmp/scenario/manuscript.md /tmp/scenario/feedback.md
tmuxllm --json --profile X "<author goal>" &
tmuxllm --json --profile X "<editor goal>" &
wait
```

### Skills

A skill is a markdown spec (`SKILL.md` with YAML frontmatter) plus optional
bundled code (`run.sh`, helpers), packaged on the same shell+filesystem
substrate the rest of tmuxllm rides on. The spec is the source of truth;
the code is whatever shell glue the skill needs.

**Where skills live** (lowest precedence first; later wins on name conflict):

- `src/tmuxllm/skills/<name>/` — bundled (ships with the package)
- `$XDG_DATA_HOME/tmuxllm/skills/<name>/` — user-installed (overrides bundled)
- `./.tmuxllm/skills/<name>/` — project-local (overrides user, relative to cwd)
- `$TMUXLLM_SKILLS_DIR` — explicit override of all of the above, used in tests

**Namespaced names.** Skill names can contain slashes (`system/author-skill`,
`email/send-via-mutt`). On disk this maps to nested directories.
`discover_skills()` walks the tree: a directory containing `SKILL.md` is
a skill (recursion stops there — its subdirectories are scripts/refs/
roles); a directory without `SKILL.md` is a namespace (recurse).

**CLI verbs** (entry point `tmuxllm-skill = "tmuxllm.skill_cli:main"`):

```
tmuxllm-skill list                       # name + description for each skill
tmuxllm-skill read <name>                # print the SKILL.md
tmuxllm-skill run <name> [args...]       # run.sh if present, else tmuxllm --json with body+args as goal
tmuxllm-skill run <name> --dry-run [args...]   # print the resolved command without executing
tmuxllm-skill init [--project]           # create user library + staging dirs (idempotent)
```

`run` execs the skill's `run.sh` with forwarded args when present; otherwise
it constructs a goal from the SKILL.md body + args and shells out to
`tmuxllm --json`. Prompt-only skills therefore consume LLM tokens via the
configured profile on every invocation.

**Bundled skills:**
- `codebase-trio` (reformed 2026-04-27) — two-agent codebase journal
  (writer + reviewer) over a deterministically pre-computed context
  bundle. `tmuxllm-skill run codebase-trio`.
- `dev-env-setup` — pure-shell venv + editable install + pytest. Zero
  LLM calls. Asymptotic limit case of full crystallisation.
- `system/author-skill` — bootstrap skill: authors other skills.
  v0 prose-only, human-in-the-loop at every refinement.

**Architecture plan:** `docs/plans/2026-04-26-skills-architecture.md` —
detailed Phase 1 task breakdown, roadmap for Phases 2-6 (agent-authored
skills, MCP-via-CLI, persistent multi-agent, full recursion, audit).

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

LLM gets arbitrary shell access through `send_text` / `send_key` / `send_line`. Sandboxing (container,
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
