---
name: tmuxllm
description: Delegate shell-heavy subtasks to tmuxllm — a tmux-native agent that handles command completion, exit codes, interactive prompts (sudo, [y/N]), timeouts, TUIs, and multi-step flows that a raw bash tool can't. Default path: shell out to `tmuxllm --json "<goal>"` from Bash and parse the JSON result `{status, summary, decisions, tokens}`. Each call runs tmuxllm's own reasoner to completion and returns a structured outcome. Reach for this whenever a task involves multi-step shell work ("install deps and run the tests", "set up this dev env", "diagnose why the build is failing"), long-running processes (dev servers, builds, log tails), interactive prompts, TUIs (vim, htop, less), or any shell work where "is the command done?" is non-trivial. For fine-grained primitives (peek at a running process, drive a specific key stroke, avoid a second LLM in the loop), use the `tmuxllm-shell` CLI. For packaged playbooks (multi-agent recipes like a codebase journal) use `tmuxllm-skill list` / `tmuxllm-skill run <name>`. An MCP-server transport (`run_task` / `shell_*`) is also available for cross-host portability (Cursor, Claude Desktop) but the CLI path is preferred for Claude Code — the shell is already the integration surface.
---

# tmuxllm

A tmux-native smart shell driver. Each tmuxllm run owns a dedicated tmux
pane and has its own reasoning loop — curated regex classifier, leaky-bucket
event coalescing, settling gates, priority bypass for time-sensitive prompts
(sudo), prompt caching, and parser-retry for malformed tool calls. You give
it a natural-language goal; it figures out the commands, observes the
output, handles prompts, and returns a summary.

The intelligence is the point. Prefer delegating a whole subgoal to
tmuxllm over orchestrating individual shell commands yourself — you spend
your tokens on the outer task, tmuxllm's reasoner spends its tokens on
the detail work.

## When to use this

Reach for tmuxllm when the task involves any of:

- **Multi-step shell work** — install deps + run tests + report results
- **Long-running processes** — dev servers, builds, test-watchers, log tails
- **Interactive prompts** — `sudo` password, `[y/N]` confirmations, REPL
  input, `apt install`-style confirmations
- **TUIs and alt-screen programs** — vim, htop, less, ncdu, ranger
- **Commands where "is it done?" is non-trivial** — fast commands that
  return in milliseconds, slow commands that emit output in bursts, or
  servers that never exit
- **Stateful workflows** — activating a virtualenv once then running
  commands inside it, `cd`'ing and expecting subsequent commands to see it

**Skip tmuxllm** when the task is a single stateless one-liner with no
completion ambiguity (`echo $HOME`, simple pipes). A native bash tool is
fine for that — tmuxllm's overhead is wasted.

## Three modes — pick delegation by default

### Mode 1 — Delegation (primary)

You give tmuxllm a goal; it runs to completion.

**Via CLI** (recommended — Claude Code already runs Bash; tmuxllm is just
another command, and the shell is tmuxllm's own design substrate):

```sh
tmuxllm --json "install npm deps and run the test suite; report failures"
→ {"status": "success", "summary": "installed 412 deps, 3 tests failed in src/foo.test.js", "decisions": 14, "tokens": {"input_tokens": 12000, "output_tokens": 800, "cache_read_tokens": 0, "cache_creation_tokens": 0}}
# Exit code: 0 on success, 1 on failure/error — branch naturally in shell.
```

Parse the single-line JSON on stdout; progress events (decision arrows,
token summary, attach hint) go to stderr and don't pollute the result.

**Via MCP** (alternative — for cross-host plug-ins like Cursor or Claude
Desktop where the host wires `tmuxllm-mcp` as an MCP server):

```
run_task(goal="install npm deps and run the test suite; report failures", timeout_s=300)
→ {"status": "success", "summary": "...", "decisions": 14, "tokens": {...}}
```

Same result shape. The MCP path adds host-side tool listing and per-tool
permission prompts but is otherwise functionally equivalent.

Status discriminator (both paths):
- `"success"` — goal achieved; trust `summary`.
- `"failure"` — LLM determined the goal can't be achieved (tests legitimately
  failing, env is broken); `summary` explains why.
- `"error"` — something unexpected broke (tmux crash, provider timeout,
  insufficient credits); `summary` is the diagnostic, with provider URLs
  preserved so it's actionable.
- `"timeout"` (MCP only — the CLI runs to completion; bound it externally
  with `timeout 600 tmuxllm --json '...'` if you need a wall-clock cap).

### Mode 2 — Primitives (advanced / fallback)

Use only when delegation is the wrong granularity — for example, you
want to peek at a long-running server mid-flight, send a single key
stroke to a TUI, or coordinate across multiple sessions with your own
reasoning. You skip tmuxllm's internal reasoner and drive commands
yourself.

**Via CLI** (recommended): each subcommand returns a single JSON line on
stdout; errors go to stderr; exit 0 = ok, 1 = runtime, 2 = usage.

```sh
SID=$(tmuxllm-shell start | jq -r .session_id)
tmuxllm-shell run "$SID" "npm test" --timeout 60
# → {"stdout": "...", "exit_code": 1, "status": "settled", "pending_patterns": []}
tmuxllm-shell observe "$SID"
# → {"scrollback": "...", "current_command": "zsh", "is_idle": true, ...}
tmuxllm-shell end "$SID"
```

Subcommands: `start` / `run` / `send-text` / `send-key` / `send-signal` /
`observe` / `wait` / `end` / `list` / `attach`. `attach` forwards to
`tmux attach` so you can watch the pane being driven live in another
terminal.

**Via MCP** (alternative — same primitives over JSON-RPC):

| Tool | Purpose |
| --- | --- |
| `shell_start(cwd?)` | Open a persistent session. Returns `{session_id}`. |
| `shell_run(session_id, command, timeout_s?, ...)` | Run one command, wait for completion. |
| `shell_send_text(session_id, text)` | Type literal text (no Enter). |
| `shell_send_key(session_id, key)` | Press a named key (Enter, Escape, Tab, arrows, F1-F12, ...). |
| `shell_send_signal(session_id, sig)` | SIGINT / SIGTERM / SIGKILL to the foreground pgroup. |
| `shell_observe(session_id)` | Read-only snapshot: scrollback, current_command, is_idle, pending_patterns. |
| `shell_wait(session_id, ...)` | Block until the pane settles or timeout. |
| `shell_end(session_id)` | Close the session. Idempotent. |

`shell_run` (both paths) returns one of three statuses:
- `"settled"` — command complete; `exit_code` valid.
- `"timeout"` — still running; `stdout` is output-so-far. Choose: call
  `wait` / `shell_wait` with longer timeout, `observe` / `shell_observe`
  to peek, or `send-signal SIGINT` / `shell_send_signal("SIGINT")` to cancel.
- `"pattern_prompt"` — blocked on `Password:` / `[y/N]`. Respond with
  `send-text` + `send-key Enter` (or the MCP equivalents).

### Mode 3 — Skills (packaged playbooks)

Use when the same multi-agent / multi-step recipe gets invoked repeatedly.
A skill is a `SKILL.md` (YAML frontmatter + body) plus optional `run.sh` —
bundled with tmuxllm or installed under `$XDG_DATA_HOME/tmuxllm/skills/`.
The skill encapsulates the topology (FIFOs, file layout, agent prompts);
you just call it.

```sh
tmuxllm-skill list                  # → "codebase-trio: three-agent ..."
tmuxllm-skill read codebase-trio    # print SKILL.md (frontmatter + body)
tmuxllm-skill run codebase-trio     # exec run.sh, or shell out to tmuxllm --json
                                    #   with body+args as goal if no run.sh
tmuxllm-skill run <name> --dry-run [args...]   # print the resolved command
```

`run` execs `run.sh` with forwarded args when present; for prompt-only
skills it constructs a goal from the body + args and shells out to
`tmuxllm --json`. The bundled `codebase-trio` (under
`src/tmuxllm/skills/codebase-trio/`) is a reference for the layout.

## Worked examples

### Example 1 — Delegation: fix failing tests

```sh
tmuxllm --json "run \`npm test\` in this repo; if any tests fail, read the
  test file, fix the bug, and rerun until they pass"
→ {"status": "success", "summary": "fixed null-check in src/parser.ts; all 47 tests pass", "decisions": 23, "tokens": {"input_tokens": 45000, "output_tokens": 3200, ...}}
```

One call. tmuxllm's inner reasoner ran `npm test`, read the failure, used
its own tools to read / edit the file, reran, repeated. You spent zero
tokens observing intermediate output.

### Example 2 — Delegation: set up a dev environment

```sh
tmuxllm --json --profile claude-opus \
  "clone https://github.com/example/repo into /tmp/work, install its
   dependencies, and confirm the test suite passes"
```

### Example 3 — Primitives: start a dev server and poll it

Delegation doesn't fit here because you want the server to keep running
while you do other work.

```sh
SID=$(tmuxllm-shell start | jq -r .session_id)
tmuxllm-shell run "$SID" "npm run dev" --timeout 10
  # → {"status": "timeout", "stdout": "... listening on :3000 ...", "exit_code": null}
  # timeout expected — the server doesn't exit
# ... do other work (e.g. make requests against the server) ...
tmuxllm-shell observe "$SID"
  # → {"scrollback": "... GET / 200 ... GET /favicon.ico 404 ...", "is_idle": false}
tmuxllm-shell send-signal "$SID" SIGINT
tmuxllm-shell wait "$SID" --timeout 5
tmuxllm-shell end "$SID"
```

### Example 4 — Primitives: handle a sudo prompt

```sh
SID=$(tmuxllm-shell start | jq -r .session_id)
tmuxllm-shell run "$SID" "sudo -k; sudo apt install -y nginx" --timeout 30
  # → {"status": "pattern_prompt", "pending_patterns": ["password"], "stdout": "... [sudo] password: "}
tmuxllm-shell send-text "$SID" "<password>"
tmuxllm-shell send-key "$SID" Enter
tmuxllm-shell wait "$SID" --timeout 60
  # → {"status": "settled"}
tmuxllm-shell end "$SID"
```

### Example 5 — Multi-agent: three agents producing a daily journal entry

Three `tmuxllm --json` processes (writer / critic / editor) coordinating
via FIFOs and files. Writer drafts a finding about a codebase, critic
validates the claims with `grep` / `git log`, editor synthesizes the
final entry. Linear handoff: each agent signals the next and exits.

```sh
mkfifo $WS/wr2cr $WS/cr2ed
tmuxllm --json "WRITER ... write $WS/draft.md; echo ready > $WS/wr2cr && echo signaled" &
tmuxllm --json "CRITIC ... read < $WS/wr2cr; verify; write $WS/critique.md; echo ready > $WS/cr2ed && echo signaled" &
tmuxllm --json "EDITOR ... read < $WS/cr2ed; write $WS/final.md; ls $WS/final.md && echo published" &
wait
cp $WS/final.md $JOURNAL/$(date +%F).md
```

Pattern: linear handoff. Each agent does its work, signals the next,
exits — no release loop, no "editor releases peers" step. The trailing
`&& echo signaled`/`&& echo published` gives the LLM a visible pane
cue that the FIFO write actually completed before it calls `done`;
without it, the LLM can exit too eagerly and kill the FIFO write
mid-flight. Same primitives (FIFO + files) as the 2-agent
editor-author demo, +1 peer. Full runnable version is bundled as a
skill: `tmuxllm-skill run codebase-trio` (source under
`src/tmuxllm/skills/codebase-trio/`).

## Setup

Install for shell use (no MCP extras needed):

```sh
pipx install /path/to/tmuxllm-clone     # globally callable
# or in a venv:
pip install -e .
```

The `tmuxllm` and `tmuxllm-shell` commands are then on PATH. That's the
whole setup for the recommended path — no MCP server, no host config.

**MCP-host integration** (optional, for Cursor / Claude Desktop / any
host that wires MCP servers as subprocesses):

```sh
pipx install 'tmuxllm[mcp]'       # adds the mcp dependency
```
```json
{ "mcpServers": { "tmuxllm": { "command": "tmuxllm-mcp" } } }
```

Provider API key must be set in the environment of whichever process
runs `tmuxllm` (CLI) or `tmuxllm-mcp` (MCP). The profile determines
which env var:
- `claude-opus` (default): `ANTHROPIC_API_KEY`
- `openrouter-sonnet`, `openrouter-gemini-3-flash`: `OPENROUTER_API_KEY`
- `openai-gpt4o-mini`: `OPENAI_API_KEY`
- `lmstudio`, `ollama-qwen`: none (local)

The CLI / MCP server — not the calling agent — pays the LLM bill for
delegated work.

## Pitfalls

- **Don't nest delegation.** If you're already inside a tmuxllm-driven
  pane (unusual), invoking `tmuxllm` again spawns another tmux server
  and another reasoner. Works, but doubles the token cost.
- **Don't reuse a primitives session across unrelated tasks.** State
  leaks between them. Start fresh per task unless you deliberately want
  the accumulated shell state.
- **CLI has no built-in wall-clock timeout.** It runs to completion;
  multi-step goals legitimately take minutes. Bound externally with
  `timeout 600 tmuxllm --json '...'` if you need a ceiling. (The MCP
  `run_task` does have a `timeout_s` parameter, default 300s.)
- **Scrollback is bounded** (tmux default 2000 lines). Very chatty
  commands may scroll out of `tmuxllm-shell observe` — but the
  delegation `summary` is already condensed, another reason to prefer
  delegation.
- **CWD matters.** `tmuxllm` runs in the directory where you invoke it.
  Pass `cd /path && tmuxllm --json '...'` (or `--pane` to attach to an
  existing pane) for anything file-system-sensitive.
- **The `--json` shape is a contract.** Skills + scripts parse
  `{status, summary, decisions, tokens: {input_tokens, output_tokens,
  cache_read_tokens, cache_creation_tokens}}`. A pinned test
  (`tests/test_cli.py::test_cli_json_output_shape_is_pinned`) guards
  this — if you change the shape, expect breakage in callers.
