"""MCP server exposing ShellSession primitives as tools.

Positioning: an external LLM agent (Claude Code, Cursor, ChatGPT with MCP)
calls these tools instead of running raw `bash -c` through a generic
process-exec tool. tmuxllm handles the uncertainty the agent would
otherwise reinvent: command completion (sentinel-echo), exit codes,
interactive prompt detection (password / [y/N]), long-running processes
(timeout → structured status), TUI state (pane_log preserves ANSI).

Transport: stdio (the FastMCP default). Suitable for Claude Code, Cursor,
Desktop, and any host that spawns the server as a subprocess. For remote /
shared deployments, swap to `mcp.run(transport="streamable-http")` in main().

Session model: multiple concurrent `ShellSession`s live in a module-level
registry keyed by UUID. Each session owns its own dedicated tmux server
(separate socket) so sessions can't interfere. An agent typically opens
one session at the start of a task and closes it at the end; opening
multiple in parallel is supported for concurrent command execution.
"""
from __future__ import annotations

import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from .shell_session import ShellSession

log = logging.getLogger(__name__)

mcp = FastMCP("tmuxllm-shell")

_SESSIONS: dict[str, ShellSession] = {}


def _get(session_id: str) -> ShellSession:
    session = _SESSIONS.get(session_id)
    if session is None:
        raise ValueError(
            f"unknown session_id: {session_id!r} — call shell_start first",
        )
    return session


@mcp.tool()
async def shell_start(cwd: str | None = None) -> dict[str, str]:
    """Start a new shell session in a dedicated tmux pane.

    Call this first; pass the returned `session_id` to every other shell_*
    tool. Sessions are isolated — each runs in its own tmux server so
    parallel sessions can't interfere.

    Args:
        cwd: Working directory for the shell. Defaults to the server's CWD.

    Returns:
        {"session_id": "<uuid>"}
    """
    session = await ShellSession.create(cwd=cwd)
    _SESSIONS[session.id] = session
    return {"session_id": session.id}


@mcp.tool()
async def shell_run(
    session_id: str,
    command: str,
    timeout_s: float = 30.0,
    settle_ms: int = 300,
    capture_exit_code: bool = True,
) -> dict[str, Any]:
    """Send `command`, press Enter, wait for completion, return output.

    Completion detection: when `capture_exit_code=True` (default), tmuxllm
    appends a sentinel echo and waits for it to appear in the pane — this
    is reliable even for sub-millisecond commands. When False, falls back
    to pane-quiet settling (for commands inside a REPL where `; echo $?`
    would be a syntax error).

    `status` discriminator:
      - "settled"        — completion detected; `exit_code` is valid.
      - "timeout"        — `timeout_s` elapsed without completion. `stdout`
                           reflects output-so-far; `exit_code` is null. The
                           command is still running — consider shell_observe,
                           shell_send_signal("SIGINT"), or shell_wait.
      - "pattern_prompt" — a HIGH-priority pattern (e.g. `Password:`) fired
                           during the wait. The command is likely blocked
                           for input. Respond with shell_send_text +
                           shell_send_key("Enter").

    Args:
        session_id: From shell_start.
        command: Shell command to run.
        timeout_s: Max wall-time to wait before giving up (status=timeout).
        settle_ms: Quiet-window size for the fallback settling path. Only
            used when capture_exit_code=False.
        capture_exit_code: If True (default), append a sentinel echo to
            capture the exit code; if False, skip it (e.g. commands run
            inside a REPL).

    Returns:
        {"stdout": str, "exit_code": int|null, "status": str,
         "pending_patterns": list[str]}
    """
    result = await _get(session_id).run(
        command,
        timeout_s=timeout_s,
        settle_ms=settle_ms,
        capture_exit_code=capture_exit_code,
    )
    return {
        "stdout": result.stdout,
        "exit_code": result.exit_code,
        "status": result.status,
        "pending_patterns": list(result.pending_patterns),
    }


@mcp.tool()
async def shell_send_text(session_id: str, text: str) -> dict[str, bool]:
    """Type literal text into the pane WITHOUT submitting.

    Use for interactive prompts where shell_run isn't appropriate — e.g.
    answering a sudo password prompt that surfaced with status=pattern_prompt.
    Follow with shell_send_key("Enter") to submit.
    """
    await _get(session_id).send_text(text)
    return {"ok": True}


@mcp.tool()
async def shell_send_key(session_id: str, key: str) -> dict[str, bool]:
    """Press one named tmux key.

    Accepted keys: Enter, Tab, BTab, BSpace, Escape, Space, Up, Down, Left,
    Right, PageUp, PageDown, Home, End, IC, DC, F1-F12. Modifier combos
    (C-x, M-x) are not supported — use shell_send_signal for Ctrl-C.
    """
    await _get(session_id).send_key(key)
    return {"ok": True}


@mcp.tool()
async def shell_send_signal(session_id: str, signal: str) -> dict[str, bool]:
    """Send a Unix signal to the pane's foreground process group.

    Targets the foreground process group (tpgid) via ps + killpg, not the
    shell itself — so SIGINT cancels `sleep 5` without killing the shell.
    Accepted signals: SIGINT, SIGTERM, SIGKILL. Use SIGINT to cancel a
    stuck shell_run.
    """
    await _get(session_id).send_signal(signal)
    return {"ok": True}


@mcp.tool()
async def shell_observe(
    session_id: str, scrollback_lines: int = 200,
) -> dict[str, Any]:
    """Read-only snapshot of the pane. No side effects.

    Useful to check on a long-running command after a shell_run timeout,
    or to inspect state mid-session. `is_idle=True` means the shell is at
    its prompt (foreground command is the shell itself); `is_idle=False`
    means a command is running.
    """
    obs = await _get(session_id).observe(scrollback_lines=scrollback_lines)
    return {
        "scrollback": obs.scrollback,
        "current_command": obs.current_command,
        "is_idle": obs.is_idle,
        "pending_patterns": list(obs.pending_patterns),
        "epoch": obs.epoch,
    }


@mcp.tool()
async def shell_wait(
    session_id: str, timeout_s: float = 30.0, settle_ms: int = 300,
) -> dict[str, str]:
    """Block until the pane settles (quiet for settle_ms) or `timeout_s`.

    Useful after a manual shell_send_text/shell_send_key pair when you
    didn't go through shell_run. Returns the same status discriminator as
    shell_run ("settled"/"timeout"/"pattern_prompt").
    """
    status = await _get(session_id).wait_for_idle(
        timeout_s=timeout_s, settle_ms=settle_ms,
    )
    return {"status": status}


@mcp.tool()
async def shell_end(session_id: str) -> dict[str, bool]:
    """Close the session — stops the pipeline and kills the tmux server.

    Idempotent. Unknown session_ids are treated as already-closed (no
    error) so retry semantics in the transport layer can't wedge an
    agent's cleanup phase.
    """
    session = _SESSIONS.pop(session_id, None)
    if session is not None:
        await session.close()
    return {"ok": True}


def main() -> None:
    """Entry point for the `tmuxllm-mcp` console script.

    Runs the FastMCP server on stdio — the transport Claude Code / Cursor /
    Claude Desktop / Codex use when they spawn an MCP server as a
    subprocess. No arguments; configuration is via the host's MCP config.
    """
    mcp.run()


if __name__ == "__main__":
    main()
