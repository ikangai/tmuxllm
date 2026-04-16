import pytest

from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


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
    import asyncio

    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, "echo hello")
    await t.send_enter(pane_id)
    # Give the shell time to run + render.
    await asyncio.sleep(0.3)
    text = await t.capture_pane(pane_id)
    assert "hello" in text
