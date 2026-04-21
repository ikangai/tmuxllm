---
name: tmuxllm
description: Delegate shell-heavy subtasks to tmuxllm — a tmux-native agent that handles command completion, exit codes, interactive prompts (sudo, [y/N]), timeouts, TUIs, and multi-step flows that a raw bash tool can't. Use the `run_task` MCP tool (preferred) or shell out to `tmuxllm --json "<goal>"` when MCP isn't available; each call runs tmuxllm's own reasoner to completion and returns a structured result. Reach for this whenever a task involves multi-step shell work ("install deps and run the tests", "set up this dev env", "diagnose why the build is failing"), long-running processes (dev servers, builds, log tails), interactive prompts, TUIs (vim, htop, less), or any shell work where "is the command done?" is non-trivial. For fine-grained primitives (peek at a running process, drive a specific key stroke, avoid a second LLM in the loop), fall back to the `shell_*` MCP tools or `tmuxllm-shell` CLI — but prefer delegation by default.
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

## Two modes — pick delegation by default

### Mode 1 — Delegation (primary)

You give tmuxllm a goal; it runs to completion.

**Via MCP** (preferred — call one tool and wait):

```
run_task(
  goal="install npm deps and run the test suite; report failures",
  timeout_s=300
)
→ {"status": "success", "summary": "installed 412 deps, 3 tests failed in src/foo.test.js", "decisions": 14, "tokens": {...}}
```

**Via CLI** (for shell-only agents / scripts / CI):

```sh
tmuxllm --json "install npm deps and run the test suite; report failures"
→ {"status": "success", "summary": "...", "decisions": 14, "tokens": {...}}
# Exit code: 0 on success, 1 on failure/error — branch naturally in shell.
```

Status discriminator:
- `"success"` — goal achieved; trust `summary`.
- `"failure"` — LLM determined the goal can't be achieved (tests legitimately
  failing, env is broken); `summary` explains why.
- `"error"` — something unexpected broke (tmux crash, provider timeout);
  `summary` is the exception message.
- `"timeout"` (MCP only) — `timeout_s` elapsed before the inner loop
  finished.

### Mode 2 — Primitives (advanced / fallback)

Use only when delegation is the wrong granularity — for example, you
want to peek at a long-running server mid-flight, send a single key
stroke to a TUI, or coordinate across multiple sessions with your own
reasoning. You skip tmuxllm's internal reasoner and drive commands
yourself.

**Via MCP**:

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

`shell_run` returns one of three statuses:
- `"settled"` — command complete; `exit_code` valid.
- `"timeout"` — still running; `stdout` is output-so-far. Choose: call
  `shell_wait` with longer timeout, `shell_observe` to peek, or
  `shell_send_signal("SIGINT")` to cancel.
- `"pattern_prompt"` — blocked on `Password:` / `[y/N]`. Respond with
  `shell_send_text` + `shell_send_key("Enter")`.

**Via CLI** (shell-only agents): `tmuxllm-shell start` / `run` / `send-text` /
`send-key` / `send-signal` / `observe` / `wait` / `end` / `list` / `attach`.
Same semantics; JSON on stdout.

## Worked examples

### Example 1 — Delegation: fix failing tests

```
run_task(goal="run `npm test` in this repo; if any tests fail, read the
  test file, fix the bug, and rerun until they pass", timeout_s=600)
→ {"status": "success", "summary": "fixed null-check in src/parser.ts; all 47 tests pass", "decisions": 23, "tokens": {"input_tokens": 45000, "output_tokens": 3200, ...}}
```

One call. tmuxllm's inner reasoner ran `npm test`, read the failure, used
its own tools to read / edit the file, reran, repeated. You spent zero
tokens observing intermediate output.

### Example 2 — Delegation: set up a dev environment

```
tmuxllm --json --profile claude-opus \
  "clone https://github.com/example/repo into /tmp/work, install its
   dependencies, and confirm the test suite passes"
```

### Example 3 — Primitives: start a dev server and poll it

Delegation doesn't fit here because you want the server to keep running
while you do other work.

```
shell_start() → {"session_id": "abc"}
shell_run("abc", "npm run dev", timeout_s=10)
  → {"status": "timeout", "stdout": "... listening on :3000 ...", "exit_code": null}
  # timeout expected — the server doesn't exit
# ... do other work (e.g. make requests against the server) ...
shell_observe("abc")
  → {"scrollback": "... GET / 200 ... GET /favicon.ico 404 ...", "is_idle": false}
shell_send_signal("abc", "SIGINT")
shell_wait("abc", timeout_s=5)
shell_end("abc")
```

### Example 4 — Primitives: handle a sudo prompt

```
shell_start() → {"session_id": "xyz"}
shell_run("xyz", "sudo -k; sudo apt install -y nginx", timeout_s=30)
  → {"status": "pattern_prompt", "pending_patterns": ["password"], "stdout": "... [sudo] password: "}
shell_send_text("xyz", "<password>")
shell_send_key("xyz", "Enter")
shell_wait("xyz", timeout_s=60)
  → {"status": "settled"}
shell_end("xyz")
```

## Setup

Install with the `mcp` extra:

```sh
pipx install 'tmuxllm[mcp]'       # globally callable
# or in a venv:
pip install -e '.[mcp]'
```

**For MCP hosts** (Claude Code, Cursor, Claude Desktop), add to the
host's MCP config:

```json
{ "mcpServers": { "tmuxllm": { "command": "tmuxllm-mcp" } } }
```

**For shell-only agents**, the `tmuxllm` and `tmuxllm-shell` commands
are on PATH after install.

Provider API key must be set in the server's environment for `run_task`
or `tmuxllm --json` — the profile determines which:
- `claude-opus` (default): `ANTHROPIC_API_KEY`
- `openrouter-sonnet`, `openrouter-gemini-3-flash`: `OPENROUTER_API_KEY`
- `openai-gpt4o-mini`: `OPENAI_API_KEY`
- `lmstudio`, `ollama-qwen`: none (local)

The MCP server / CLI — not the calling agent — pays the LLM bill for
delegated work.

## Pitfalls

- **Don't nest delegation.** If you're already inside a tmuxllm-driven
  pane (unusual), calling `run_task` again spawns another tmux server
  and another reasoner. Works, but doubles the token cost.
- **Don't reuse a primitives session across unrelated tasks.** State
  leaks between them. Start fresh per task unless you deliberately want
  the accumulated shell state.
- **`run_task` timeouts default to 300s.** Multi-step goals can
  legitimately take longer — pass `timeout_s` generously.
- **Scrollback is bounded** (tmux default 2000 lines). Very chatty
  commands may scroll out of `shell_observe` but `run_task`'s
  `summary` is already condensed — another reason to prefer delegation.
- **`run_task` runs in the server's CWD** unless you pass `cwd`. Pass
  it explicitly for anything file-system-sensitive.
