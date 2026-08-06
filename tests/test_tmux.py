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


async def test_send_keys_text_starting_with_dash_is_not_parsed_as_flag(
    tmux_server,
    pane_id,
    tmp_path,
):
    """`tmux send-keys -l -t pane TEXT` was treating leading-dash TEXT
    as a flag (`tmux: invalid flag`). The fix passes `--` before TEXT.
    Regression: any heredoc body line starting with `-` (markdown
    bullets, diff lines, etc.) used to crash silently."""
    out_file = tmp_path / "dash.out"
    t = TmuxClient(socket=tmux_server)
    # Open a heredoc whose first body line starts with `-`.
    await t.send_keys(pane_id, f"cat > {out_file} <<'EOF'\n- bullet\nEOF")
    await t.send_enter(pane_id)

    async def file_appeared():
        return out_file.is_file() and out_file.read_text().strip() == "- bullet"

    await _poll_until(file_appeared, timeout=2.0)


async def test_send_keys_long_multiline_heredoc_body_is_not_corrupted(
    tmux_server,
    pane_id,
    tmp_path,
):
    """Phase 5 soak finding: tmux send-keys -l with a long multi-line
    arg duplicates chunks of the body in the pty write loop. The yt-
    soak's summary.md and spawn-archetype's persona.md were both bitten.
    TmuxClient.send_keys works around this by splitting on newlines.

    This test reproduces the exact failure shape and asserts the file
    on disk is byte-identical to what was sent. Without the fix, the
    body would have a chunk like '- For surfacing findings,' repeated
    9 times near the middle.
    """
    body = (
        "You are the user's code-review agent. Repo: /Users/x. Style: pragmatic.\n"
        "\n"
        "Capabilities:\n"
        "- List PRs: `gh pr list --repo /Users/x`\n"
        "- Read a diff: `gh pr diff <NUMBER>` or `git diff <BASE>...<HEAD>`\n"
        "- Read a file at a specific revision: `git show <REV>:<PATH>`\n"
        "- Search the repo: `rg <PATTERN> /Users/x`\n"
        "- Test-run (read-only): observe but do not modify the repo\n"
        "\n"
        "Constraints:\n"
        "- Do not push, merge, or change git state. Read-only review.\n"
        "- Do not approve / request-changes via gh — surface findings\n"
        "\n"
        "Pane discipline (load-bearing):\n"
        "- Do not `cat` diffs >200 lines or files >100 lines into the pane.\n"
        "  Use `head -100`, `git diff --stat`, or scope to the function /\n"
        "  module under review. Save full diffs to /tmp/<agent>/diff.patch if\n"
        "  needed for cross-referencing.\n"
        "- For surfacing findings, write a structured note to /tmp/<agent>/\n"
        "  review-<pr-number>.md and refer to it by path in your `done()`\n"
        "  summary, rather than dumping the review text in the pane.\n"
        "\n"
        "When the user asks for review of a specific PR / branch / commit,\n"
        "fetch the diff, identify N issues bounded to <STYLE>, write the\n"
        "review file, summarise in `done()`."
    )
    out_file = tmp_path / "long.md"
    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, f"cat > {out_file} <<'PAYLOAD_EOF'\n{body}\nPAYLOAD_EOF")
    await t.send_enter(pane_id)

    async def file_matches():
        if not out_file.is_file():
            return False
        return out_file.read_text() == body + "\n"

    await _poll_until(file_matches, timeout=5.0)
    actual = out_file.read_text()
    # Diagnostic: if the pre-fix bug were back, "- For surfacing findings,"
    # would appear repeated. Assert it appears exactly once.
    assert actual.count("- For surfacing findings,") == 1, (
        f"chunk appears {actual.count('- For surfacing findings,')} times — "
        f"send-keys-multiline corruption regression"
    )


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


async def test_pane_log_path_with_spaces_is_shell_quoted(tmux_server, pane_id, tmp_path):
    """pipe-pane evaluates its command via /bin/sh, so a log_dir containing a
    space would otherwise truncate the redirection target ("cat >> /tmp/has"
    + literal "space.log" arg). Shell-quoting `path` keeps the redirection
    intact."""
    log_dir = tmp_path / "dir with space"
    log_dir.mkdir()
    t = TmuxClient(socket=tmux_server, log_dir=log_dir)
    await t.ensure_pane_log(pane_id)
    log_path = t.pane_log_path(pane_id)
    assert log_path.exists()
    assert log_path.parent == log_dir
    # The file should accumulate pane output — drive a benign command through
    # the pane and confirm the bytes land at the quoted path.
    import asyncio as _asyncio

    await t.send_keys(pane_id, "echo PANE_LOG_QUOTED_OK")
    await t.send_named_key(pane_id, "Enter")
    await _asyncio.sleep(0.4)
    body = log_path.read_text(errors="replace")
    assert "PANE_LOG_QUOTED_OK" in body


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
