import pytest

from tmuxllm.installer import install_pane_hooks
from tmuxllm.tmux import TmuxClient


# Removed: test_install_sets_monitor_options /
# test_install_sets_hooks_for_activity_silence_bell. The
# alert-activity/-silence/-bell hook path was non-functional in
# production (see docs/plans/2026-04-29-sensor-stall-investigation.md).
# install_pane_hooks now uses pipe-pane via ensure_pane_log instead;
# tests for that path live further down in this file.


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


# --- pipe-pane: replaces the broken alert-activity hook path ---


@pytest.mark.tmux
async def test_install_sets_pipe_pane_to_output_trigger(tmux_server, pane_id, tmp_path):
    """install_pane_hooks must wire `tmux pipe-pane` to the bundled
    pane-output-trigger script. Verifies via tmux's `display-message`
    pane_pipe flag — `1` means pipe-pane is active for this pane.

    Without this, the broken alert-activity hook path is the only edge-
    driven event source — and per
    `docs/plans/2026-04-29-sensor-stall-investigation.md` it has never
    fired in production. pipe-pane bypasses tmux's monitor-* gating
    entirely.
    """
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))
    pipe_flag = await t._run("display-message", "-p", "-t", pane_id, "#{pane_pipe}")
    assert pipe_flag.strip() == "1", f"expected pipe-pane active; got {pipe_flag!r}"


@pytest.mark.tmux
async def test_pipe_pane_emits_activity_on_output(tmux_server, pane_id, short_tmp):
    """End-to-end: with pipe-pane installed, output to the pane must
    arrive at the agent socket as `activity <pane>` lines. This is the
    exact failure mode that left the wake-gate Task 4 stall — output
    visible in capture-pane but no event reached the listener.

    Uses `short_tmp` (not `tmp_path`) because pytest's tmp_path lives
    deep enough on macOS to exceed AF_UNIX SUN_PATH (104 bytes).
    """
    import asyncio
    import os

    t = TmuxClient(socket=tmux_server)
    socket_path = short_tmp / "agent.sock"

    # Stand up a tiny listener mirroring HookListener's protocol.
    received: list[str] = []
    if os.path.exists(socket_path):
        os.unlink(socket_path)
    socket_path.parent.mkdir(parents=True, exist_ok=True)

    async def accept(reader, writer):
        try:
            async for line in reader:
                received.append(line.decode().strip())
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(accept, path=str(socket_path))

    try:
        await install_pane_hooks(t, pane_id, socket_path=str(socket_path))
        await asyncio.sleep(0.5)  # let the trigger spin up
        baseline = len(received)
        # Trigger output. send-keys + Enter produces output (the typed
        # text + the command's stdout + the next prompt).
        await t.send_keys(pane_id, "echo PIPE_PANE_TEST_MARKER")
        await t.send_named_key(pane_id, "Enter")

        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
            if len(received) > baseline:
                break
            await asyncio.sleep(0.05)

        new = received[baseline:]
        assert any(line.startswith("activity") for line in new), (
            f"expected at least one 'activity' line; got {new!r}"
        )
    finally:
        server.close()
        await server.wait_closed()
        if os.path.exists(socket_path):
            os.unlink(socket_path)
