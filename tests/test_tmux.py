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
