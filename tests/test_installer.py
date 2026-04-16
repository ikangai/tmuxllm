import pytest

from tmuxllm.installer import install_pane_hooks
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_install_sets_monitor_options(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))

    monitor_activity = await t._run("show-options", "-t", pane_id, "-p", "monitor-activity")
    assert "on" in monitor_activity
    monitor_bell = await t._run("show-options", "-t", pane_id, "-p", "monitor-bell")
    assert "on" in monitor_bell


async def test_install_sets_hooks_for_activity_silence_bell(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))

    # TmuxClient.set_hook uses session scope via -t <pane>.
    hooks_out = await t._run("show-hooks", "-t", pane_id)
    # All three hooks should be registered.
    assert "alert-activity" in hooks_out
    assert "alert-silence" in hooks_out
    assert "alert-bell" in hooks_out
    # They should reference the trigger script.
    assert "agent-trigger" in hooks_out


async def test_install_creates_socket_parent_dir(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "nested" / "dirs" / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))
    assert (tmp_path / "nested" / "dirs").is_dir()
