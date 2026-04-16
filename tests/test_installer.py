import pytest

from tmuxllm.installer import install_pane_hooks
from tmuxllm.tmux import TmuxClient


@pytest.mark.tmux
async def test_install_sets_monitor_options(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))

    monitor_activity = await t._run("show-options", "-t", pane_id, "-p", "monitor-activity")
    assert "on" in monitor_activity
    monitor_bell = await t._run("show-options", "-t", pane_id, "-p", "monitor-bell")
    assert "on" in monitor_bell


@pytest.mark.tmux
async def test_install_sets_hooks_for_activity_silence_bell(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))

    hooks_out = await t._run("show-hooks", "-t", pane_id)
    assert "alert-activity" in hooks_out
    assert "alert-silence" in hooks_out
    assert "alert-bell" in hooks_out
    assert "agent-trigger" in hooks_out


@pytest.mark.tmux
async def test_install_creates_socket_parent_dir(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "nested" / "dirs" / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))
    assert (tmp_path / "nested" / "dirs").is_dir()


def test_build_hook_cmd_survives_single_quote_in_path():
    """Generated tmux command must be shell-safe even when the path contains single quotes."""
    import subprocess

    from tmuxllm.installer import _build_hook_cmd

    tricky = "/tmp/has 'single'/quotes.sock"
    cmd = _build_hook_cmd(kind="activity", trigger="/bin/trigger", socket_path=tricky)
    # Strip the run-shell wrapper and pass the inner string to sh -c.
    # If quoting is broken, sh will either error or mis-parse.
    assert cmd.startswith("run-shell ")
    inner = cmd[len("run-shell ") :].strip()
    # tmux passes inner to sh -c after its own parsing; simulate with shell.
    # Unwrap the outer single quotes tmux uses.
    assert inner.startswith("'") and inner.endswith("'"), f"expected ' wrapping: {inner!r}"
    inner_unwrapped = inner[1:-1].replace("'\\''", "'")
    r = subprocess.run(
        ["sh", "-c", f'set -- {inner_unwrapped}; echo "args=$#"'],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, f"shell rejected inner cmd: {r.stderr}"


def test_build_hook_cmd_contains_kind_and_paths():
    from tmuxllm.installer import _build_hook_cmd

    cmd = _build_hook_cmd(kind="activity", trigger="/tmp/trig", socket_path="/tmp/s.sock")
    assert "activity" in cmd
    assert "/tmp/trig" in cmd
    assert "/tmp/s.sock" in cmd
    assert "#{pane_id}" in cmd
