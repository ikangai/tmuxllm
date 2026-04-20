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


async def test_pane_flags_returns_cmd_and_alt_off_for_fresh_shell(tmux_server, pane_id):
    """Freshly spawned shell is not in alternate-screen; pane_flags reports
    both the current command and alternate_on=False in one RPC."""
    t = TmuxClient(socket=tmux_server)
    flags = await t.pane_flags(pane_id)
    assert flags.current_command  # some shell name
    assert flags.alternate_on is False


async def test_pane_flags_sees_alt_screen_toggle(tmux_server, pane_id):
    """When the pane writes the alt-screen enter sequence (what top/vim/less
    do on startup), pane_flags reports alternate_on=True."""
    t = TmuxClient(socket=tmux_server)
    # `tput smcup` emits the alternate-screen enter sequence; portable enough
    # for our purposes since the fixture uses the user's default terminfo.
    await t.send_keys(pane_id, "tput smcup")
    await t.send_enter(pane_id)

    async def alt_on():
        f = await t.pane_flags(pane_id)
        return f.alternate_on

    await _poll_until(alt_on, timeout=2.0)

    await t.send_keys(pane_id, "tput rmcup")
    await t.send_enter(pane_id)

    async def alt_off():
        f = await t.pane_flags(pane_id)
        return f.alternate_on is False

    await _poll_until(alt_off, timeout=2.0)


async def test_pane_log_is_created_with_private_mode(tmux_server, pane_id, tmp_path):
    """Pane logs contain every byte the pane emits — including any secrets
    that happen to echo — so the file must not be world-readable under a
    permissive umask. Guards README §Security claim."""
    t = TmuxClient(socket=tmux_server, log_dir=tmp_path)
    await t.ensure_pane_log(pane_id)
    log_path = t.pane_log_path(pane_id)
    assert log_path.exists()
    mode = log_path.stat().st_mode & 0o777
    assert mode == 0o600, f"pane log mode must be 0o600, got {oct(mode)}"


async def test_pane_log_mode_is_reset_on_reuse(tmux_server, pane_id, tmp_path):
    """If a prior run left a world-readable pane log in place, ensure_pane_log
    must tighten it (via fchmod on an O_NOFOLLOW-opened fd) — not just rely
    on touch()'s initial-mode argument, which is no-op when the file exists."""
    import os

    t = TmuxClient(socket=tmux_server, log_dir=tmp_path)
    # Pre-create with loose permissions to simulate a stale file.
    log_path = t.pane_log_path(pane_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.touch(mode=0o644)
    os.chmod(log_path, 0o644)
    assert log_path.stat().st_mode & 0o777 == 0o644

    await t.ensure_pane_log(pane_id)
    mode = log_path.stat().st_mode & 0o777
    assert mode == 0o600


async def test_pane_log_refuses_symlink_at_path(tmux_server, pane_id, tmp_path):
    """Classic /tmp-race vector: an attacker pre-plants a symlink at the
    predictable pane_log_path so our chmod or tmux's pipe-pane redirects
    to an attacker-chosen file. O_NOFOLLOW on open must reject this."""
    import os

    t = TmuxClient(socket=tmux_server, log_dir=tmp_path)
    log_path = t.pane_log_path(pane_id)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Point the attack target at a neutral file we own.
    target = tmp_path / "attacker_target.txt"
    target.write_text("should not be touched")
    target_mode_before = target.stat().st_mode & 0o777

    # Plant a symlink where the pane log would be created.
    os.symlink(target, log_path)
    assert log_path.is_symlink()

    # ensure_pane_log MUST refuse to follow the symlink.
    with pytest.raises(OSError):  # ELOOP from O_NOFOLLOW
        await t.ensure_pane_log(pane_id)

    # The target file's mode must be unchanged (no lateral chmod through
    # the symlink).
    assert target.stat().st_mode & 0o777 == target_mode_before
    assert target.read_text() == "should not be touched"
