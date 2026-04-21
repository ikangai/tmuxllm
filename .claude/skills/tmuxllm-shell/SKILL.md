---
name: tmuxllm-shell
description: Use the tmuxllm MCP server's shell_* tools to run shell commands in a persistent tmux-backed session. Prefer these over a generic "run bash command" tool whenever you need (1) a real exit code, (2) a shell session whose state (cwd, env, history, background jobs) persists across calls, (3) robust handling of interactive prompts (sudo password, `[y/N]`) or long-running / TUI commands, or (4) the ability to interrupt a runaway command mid-flight. Triggers: "run a shell command", "execute in the terminal", "install dependencies", "start a dev server", "tail a log", "debug failing tests interactively", or any task that would benefit from a stateful shell rather than one-shot process execution.
---

# tmuxllm-shell

A stateful shell-session MCP server. Each session is one tmux pane; state
(cwd, env, shell history, background jobs) persists across tool calls
within the session. The server handles the problems a raw `bash -c` can't:
command completion detection with real exit codes, timeout handling that
preserves partial output, interactive-prompt detection, and mid-flight
signals.

## When to reach for this skill

- You need an **exit code** you can trust (not a shell-provided `echo $?`
  that drifts after any intervening command).
- You need **state persistence** across multiple commands (activated a
  virtualenv once, then run commands inside it; `cd`'d into a directory
  and want subsequent commands to see it).
- The command is **long-running** (`npm run dev`, `pytest --watch`, `tail
  -f`) and you want to start it, observe it later, possibly signal it.
- The command is **interactive** (`sudo`, `apt install` with `[y/N]`,
  password prompts) — the server detects these and surfaces them
  structurally via `status="pattern_prompt"` so you can respond.
- You want to drive a **TUI** (vim, htop, less, ncdu) — `send_text` +
  named-key `send_key` are first-class; scrollback is captured.

## When NOT to use this

- A pure pipe-chain one-liner where you don't care about state (`echo
  foo | wc -l`). A generic shell-exec tool is fine.
- File reads / writes — use the dedicated filesystem tools when available.

## Tool inventory

Call `shell_start` first; pass the returned `session_id` to every other
tool. Call `shell_end` when finished.

| Tool | Purpose |
|---|---|
| `shell_start(cwd?)` | Open a session. Returns `{session_id}`. |
| `shell_run(session_id, command, timeout_s=30, ...)` | Run a command and wait for completion. Returns `{stdout, exit_code, status, pending_patterns}`. |
| `shell_send_text(session_id, text)` | Type text WITHOUT Enter (for prompt responses, REPL input). |
| `shell_send_key(session_id, key)` | Press a named key: Enter, Escape, Tab, arrows, F1-F12, etc. |
| `shell_send_signal(session_id, signal)` | SIGINT / SIGTERM / SIGKILL to the foreground process group. |
| `shell_observe(session_id)` | Read-only snapshot: scrollback, current_command, is_idle, pending_patterns, epoch. |
| `shell_wait(session_id, timeout_s=30, settle_ms=300)` | Block until the pane settles or timeout. Use after manual send_text/send_key. |
| `shell_end(session_id)` | Close the session. Idempotent. |

## The `status` discriminator on `shell_run`

- **`settled`** — the command completed; `exit_code` is valid; treat
  `stdout` as complete.
- **`timeout`** — `timeout_s` elapsed without completion. `stdout` is
  output-so-far; `exit_code` is null; the command is still running.
  Choose one of:
  - Call `shell_wait` with a longer timeout to let it finish.
  - Call `shell_observe` to peek at current state.
  - Call `shell_send_signal(session_id, "SIGINT")` to cancel.
- **`pattern_prompt`** — an interactive prompt was detected (e.g.
  `Password:`, `[y/N]`). `pending_patterns` names which one. The
  command is blocked waiting for input. Respond with
  `shell_send_text` + `shell_send_key("Enter")`.

## Worked example: fix failing tests

```
1. shell_start → {session_id: "abc123…"}
2. shell_run(session_id, "cd ~/project && npm install", timeout_s=120)
   → {status: "settled", exit_code: 0, stdout: "…added 243 packages…"}
3. shell_run(session_id, "npm test", timeout_s=300)
   → {status: "settled", exit_code: 1, stdout: "…FAIL src/foo.test.js…"}
4. (read the file, edit it using separate filesystem tools)
5. shell_run(session_id, "npm test", timeout_s=300)
   → {status: "settled", exit_code: 0, stdout: "…all 42 tests passed…"}
6. shell_end(session_id)
```

Note that step 2's `cd` persists through step 3 — that's the main win
over one-shot process execution.

## Worked example: handle a sudo prompt

```
1. shell_start → {session_id: "xyz789…"}
2. shell_run(session_id, "sudo apt install -y nginx", timeout_s=30)
   → {status: "pattern_prompt", pending_patterns: ["password"],
      stdout: "…[sudo] password for user: "}
3. shell_send_text(session_id, "…the password…")
4. shell_send_key(session_id, "Enter")
5. shell_wait(session_id, timeout_s=60)
   → {status: "settled"}
6. shell_observe(session_id) → inspect final state
7. shell_end(session_id)
```

## Worked example: start a dev server, observe, stop it

```
1. shell_start → {session_id: "dev1…"}
2. shell_run(session_id, "npm run dev", timeout_s=10)
   → {status: "timeout", stdout: "…listening on :3000…", exit_code: null}
   (timeout is expected — the server doesn't exit)
3. (do other work with the server running; optionally spawn a second
    session for concurrent commands)
4. shell_send_signal(session_id, "SIGINT")
5. shell_wait(session_id, timeout_s=5)
6. shell_end(session_id)
```

## Notes and pitfalls

- **`capture_exit_code=False`** is needed if you're calling into a REPL
  (python, node, psql) where `; echo $?` would be a syntax error. In
  that mode, completion is detected by pane-quiet settling, which is
  less reliable than the sentinel approach.
- **Do not reuse a session across unrelated tasks** — state leaks
  between them. Start a fresh session for each task unless you
  deliberately want the accumulated context.
- **`shell_observe().is_idle == True`** means the shell is at its
  prompt; `False` means a command is running. Useful for polling
  without blocking.
- **Scrollback is bounded** (tmux default is 2000 lines). For very
  chatty commands, parse `stdout` from `shell_run` directly rather
  than capturing via `shell_observe` after the fact.
- **The server spawns one tmux server per session** on a dedicated
  socket. These are isolated from your own tmux if you have one
  running.
