"""ShellSession — the Reasoner-less entry point for external LLM agents.

Positioning (see README §MCP): tmuxllm exposes its sensing + settling +
pattern-matching machinery to other models so they don't have to reinvent
"is this command done?" themselves. ShellSession is the async Python API
behind that exposure; the MCP server (mcp_server.py) is a thin wrapper.
"""

from __future__ import annotations

import asyncio

import pytest

from tmuxllm.shell_session import Observation, RunResult, ShellSession

pytestmark = pytest.mark.tmux


async def test_shell_run_returns_stdout_and_zero_exit_code(short_tmp):
    """Happy path: `echo hello` settles cleanly with exit_code=0 and stdout
    containing the echoed text. The sentinel-echo trailer must be stripped
    from the returned stdout — callers shouldn't see the bookkeeping."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        result = await session.run("echo hello", timeout_s=10.0)
        assert isinstance(result, RunResult)
        assert result.exit_code == 0
        assert result.status == "settled"
        assert "hello" in result.stdout
        assert "__TMUXLLM_EXIT_" not in result.stdout
    finally:
        await session.close()


async def test_shell_run_captures_nonzero_exit_code(short_tmp):
    """`false` exits 1; the sentinel captures that."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        result = await session.run("false", timeout_s=10.0)
        assert result.exit_code == 1
        assert result.status == "settled"
    finally:
        await session.close()


async def test_shell_run_timeout_surfaces_status_not_exception(short_tmp):
    """A command that outruns timeout_s must return status=timeout,
    exit_code=None — NOT raise TimeoutError. The external agent needs a
    structured signal so it can decide to wait longer or send SIGINT."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        result = await session.run("sleep 5", timeout_s=0.6, settle_ms=200)
        assert result.status == "timeout"
        assert result.exit_code is None
    finally:
        await session.close()


async def test_shell_run_preserves_stdout_even_on_timeout(short_tmp):
    """If the command produced output before timing out, that output must
    still be in `result.stdout`. A `tail -f`-style long-running process
    that prints then blocks is the canonical case — the agent needs to
    see the prefix to decide what to do."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        # Print, then sleep — the print must appear before timeout kicks in.
        result = await session.run(
            "echo preamble; sleep 5",
            timeout_s=0.8,
            settle_ms=200,
        )
        assert result.status == "timeout"
        assert "preamble" in result.stdout
    finally:
        await session.close()


async def test_shell_send_text_and_key_manual_flow(short_tmp):
    """Primitives flow: send_text + send_key + wait_for_idle. Exercises the
    path an external agent would use for interactive / multi-step input
    (e.g. answering a prompt mid-command) where `run` isn't appropriate."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        await session.send_text("echo from-primitives")
        await session.send_key("Enter")
        status = await session.wait_for_idle(timeout_s=10.0, settle_ms=200)
        assert status in ("settled", "timeout")
        obs = await session.observe()
        assert "from-primitives" in obs.scrollback
    finally:
        await session.close()


async def test_shell_observe_shape(short_tmp):
    """Observation contract: scrollback str, epoch int, is_idle bool, current
    command str. Shape is what the MCP tool returns to the external agent,
    so field presence + types are load-bearing."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        obs = await session.observe()
        assert isinstance(obs, Observation)
        assert isinstance(obs.scrollback, str)
        assert isinstance(obs.epoch, int)
        assert isinstance(obs.is_idle, bool)
        assert isinstance(obs.current_command, str)
    finally:
        await session.close()


async def test_shell_session_isolated_per_instance(short_tmp):
    """Two concurrent sessions must not share pane state. This guards the
    MCP-server use case where one process serves many independent agents."""
    s1 = await ShellSession.create(agent_sock_dir=short_tmp)
    s2 = await ShellSession.create(agent_sock_dir=short_tmp)
    try:
        r1 = await s1.run("echo one", timeout_s=10.0)
        r2 = await s2.run("echo two", timeout_s=10.0)
        assert "one" in r1.stdout
        assert "two" in r2.stdout
        assert "two" not in r1.stdout  # session isolation
        assert "one" not in r2.stdout
    finally:
        await s1.close()
        await s2.close()


async def test_shell_close_is_idempotent(short_tmp):
    """Double-close must not raise. MCP transports can deliver shell_end
    twice under retry semantics; a crash on the second call would leak the
    tmux server."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    await session.close()
    await session.close()  # must not raise


async def test_shell_close_tears_down_tmux_server(short_tmp):
    """After close(), the session's tmux socket file must be gone (or at
    least the server unresponsive). Leaking a tmux server per MCP call
    would exhaust sockets within a session."""
    session = await ShellSession.create(agent_sock_dir=short_tmp)
    socket_name = session._tmux_server_socket  # noqa: SLF001 — test inspects tear-down
    assert socket_name is not None

    # Sanity: server is alive while session is open.
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        "-L",
        socket_name,
        "list-sessions",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    assert proc.returncode == 0

    await session.close()

    # After close, list-sessions must fail (server gone or socket unlinked).
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        "-L",
        socket_name,
        "list-sessions",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    await proc.wait()
    assert proc.returncode != 0
