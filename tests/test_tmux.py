import asyncio

import pytest

from tmuxllm.tmux import TmuxClient, TmuxError

pytestmark = pytest.mark.tmux


async def _poll_until(predicate, *, timeout: float = 2.0, interval: float = 0.02):  # noqa: ASYNC109
    """Poll an async predicate until it returns truthy or timeout."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last = None
    while loop.time() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate never became truthy within {timeout}s; last={last!r}")


async def test_capture_pane_returns_text(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    text = await t.capture_pane(pane_id)
    assert isinstance(text, str)


async def test_display_message_current_command(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    cmd = await t.current_command(pane_id)
    # Fresh session runs the user's default shell.
    assert cmd  # non-empty string


async def test_send_keys_literal(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, "echo hello")
    await t.send_enter(pane_id)

    async def saw_hello():
        text = await t.capture_pane(pane_id)
        return "hello" in text

    await _poll_until(saw_hello, timeout=2.0)


async def test_run_raises_tmux_error_on_failure(tmux_server):
    t = TmuxClient(socket=tmux_server)
    with pytest.raises(TmuxError) as ei:
        await t._run("kill-session", "-t", "nonexistent-session-xyz")
    assert ei.value.exit_code is not None and ei.value.exit_code != 0
    assert "nonexistent" in ei.value.stderr


async def test_run_raises_tmux_error_on_timeout(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    # Force a timeout by passing an absurdly short window. Even the fastest
    # subprocess spawn takes >1µs, so this reliably hits the timeout path.
    with pytest.raises(TmuxError) as ei:
        await t._run("display-message", "-p", "-t", pane_id, "x", timeout=0.000001)
    assert ei.value.timeout_s == 0.000001
