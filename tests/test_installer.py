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


async def test_normalise_pane_shell_sends_init_then_enter(monkeypatch):
    """`_normalise_pane_shell` types one line of init and presses Enter.

    The init disables bracketed-paste mode (bash readline + zsh ZLE) and
    zsh autosuggestions when present; trailing `clear` cleans the pane.
    Without a `bind …` followed by Enter, multi-line `send-keys -l`
    payloads (e.g. heredocs) corrupt — see plan doc §"author-skill
    runtime bug, 2026-04-27".
    """
    from tmuxllm import installer

    sent_keys: list[str] = []
    sent_named: list[str] = []

    class _StubTmux:
        async def send_keys(self, pane, text):
            sent_keys.append(text)

        async def send_named_key(self, pane, key):
            sent_named.append(key)

    await installer._normalise_pane_shell(_StubTmux(), "%0")
    assert len(sent_keys) == 1
    init = sent_keys[0]
    assert "enable-bracketed-paste off" in init
    assert "zle_bracketed_paste" in init
    assert "_zsh_autosuggest_disable" in init
    assert init.rstrip().endswith("clear")
    assert sent_named == ["Enter"]


@pytest.mark.tmux
async def test_install_runs_pane_normalisation_after_hooks(
    tmux_server,
    pane_id,
    tmp_path,
):
    """`install_pane_hooks` runs `_normalise_pane_shell` so every agent
    pane starts with bracketed paste disabled.

    Verified by sending a heredoc through `send-keys -l` after install
    and checking the output file gets written. (Pre-fix, the file would
    be empty or contain garbled content under contended runtime state.)
    """
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))

    # Wait for the init to complete (the shell needs a moment to process
    # `bind`+`clear`). Then write a heredoc and verify the file lands.
    import asyncio

    await asyncio.sleep(0.4)
    out = tmp_path / "heredoc-out.txt"
    heredoc = f'cat <<EOF > "{out}"\nalpha\nbeta\ngamma\nEOF\n'
    await t.send_keys(pane_id, heredoc)
    await t.send_named_key(pane_id, "Enter")
    await asyncio.sleep(0.5)

    assert out.exists(), f"heredoc did not produce file at {out}"
    content = out.read_text().splitlines()
    assert content == ["alpha", "beta", "gamma"], f"unexpected content: {content!r}"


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
