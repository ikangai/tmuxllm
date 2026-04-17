"""Busy-CLI pane capture scenarios.

Guiding principle (from the user):
    "The pane is the history: it contains all the information that happens
    in the session."

Anything displayed in the pane during a session should be recoverable by the
reasoner via `build_rich_payload`. These scenarios exercise the hard cases:
long output, alt-screen TUIs, paging tools, and sessions that exceed default
scrollback budgets.

Each test is a separate assertion about capture fidelity. The count of
passing tests is the autoresearch metric (higher is better).
"""
from __future__ import annotations

import asyncio
import inspect

import pytest

from tmuxllm.payload import build_rich_payload
from tmuxllm.state import AgentState
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def _run_shell(t: TmuxClient, pane: str, cmd: str, settle_s: float = 0.5) -> None:
    await t.send_keys(pane, cmd)
    await t.send_enter(pane)
    await asyncio.sleep(settle_s)


async def test_500_line_output_mostly_recoverable(tmux_server, pane_id):
    """A 500-line emission must land in the payload's scrollback (default 200 is too small)."""
    t = TmuxClient(socket=tmux_server)
    cmd = "awk 'BEGIN{for(i=0;i<500;i++) printf \"MARKER_%04d\\n\", i}'"
    await _run_shell(t, pane_id, cmd, settle_s=1.5)
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
    )
    text = payload["current_observation"]["scrollback"] + payload["current_observation"]["visible"]
    present = sum(1 for i in range(500) if f"MARKER_{i:04d}" in text)
    assert present >= 400, f"only {present}/500 markers in payload — scrollback too shallow"


async def test_scrollback_default_covers_long_build_logs(tmux_server, pane_id):
    """Default scrollback_lines must be >= 1000 to cover real build/test output."""
    sig = inspect.signature(build_rich_payload)
    default = sig.parameters["scrollback_lines"].default
    assert default >= 1000, f"scrollback_lines default too shallow: {default}"


async def test_scrollback_char_cap_fits_long_logs(tmux_server, pane_id):
    """max_scrollback_chars default must be >= 64K to fit long build logs."""
    sig = inspect.signature(build_rich_payload)
    default = sig.parameters["max_scrollback_chars"].default
    assert default >= 64_000, f"max_scrollback_chars default too small: {default}"


async def test_pre_tui_scrollback_survives_alt_screen_exit(tmux_server, pane_id):
    """After `less` (alt-screen TUI) exits, pre-TUI markers must still appear."""
    t = TmuxClient(socket=tmux_server)
    await _run_shell(t, pane_id, "echo PRE_TUI_MARKER_XYZZY", settle_s=0.3)
    await _run_shell(t, pane_id, "less /etc/hosts", settle_s=0.6)
    await t.send_named_key(pane_id, "q")
    await asyncio.sleep(0.4)
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
    )
    combined = (
        payload["current_observation"]["scrollback"]
        + payload["current_observation"]["visible"]
    )
    assert "PRE_TUI_MARKER_XYZZY" in combined


async def test_tui_body_recoverable_after_exit(tmux_server, pane_id, tmp_path):
    """Hardest scenario: content shown by an alt-screen TUI must be recoverable
    after it exits. Plain capture-pane cannot see it — the payload needs a
    pipe-pane log (or equivalent retention mechanism) to preserve this."""
    t = TmuxClient(socket=tmux_server)
    # Write a distinctive file so we can check its content ended up somewhere.
    target = tmp_path / "needle.txt"
    target.write_text("HAYSTACK_NEEDLE_QWERTY\n")
    await _run_shell(t, pane_id, f"less {target}", settle_s=0.6)
    await t.send_named_key(pane_id, "q")
    await asyncio.sleep(0.4)
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
    )

    def contains_needle(x) -> bool:
        if isinstance(x, str):
            return "HAYSTACK_NEEDLE_QWERTY" in x
        if isinstance(x, dict):
            return any(contains_needle(v) for v in x.values())
        if isinstance(x, list):
            return any(contains_needle(v) for v in x)
        return False

    assert contains_needle(payload), "TUI body not recoverable from payload"


async def test_visible_captures_running_tui_frame(tmux_server, pane_id):
    """While a TUI is running, the `visible` field must reflect the current frame."""
    t = TmuxClient(socket=tmux_server)
    await _run_shell(t, pane_id, "less /etc/hosts", settle_s=0.6)
    try:
        payload = await build_rich_payload(
            tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
        )
        visible = payload["current_observation"]["visible"]
        # `less` renders a `:` prompt on the last line of the alt-screen.
        assert ":" in visible or "END" in visible or "hosts" in visible.lower()
    finally:
        await t.send_named_key(pane_id, "q")
        await asyncio.sleep(0.2)


async def test_busy_session_keeps_earliest_command_recoverable(tmux_server, pane_id):
    """A busy session (many commands + long output) must still preserve the very
    first command invocation somewhere in the observation (scrollback or rolling
    summary). Currently this fails because scrollback is only 200 lines."""
    t = TmuxClient(socket=tmux_server)
    await _run_shell(t, pane_id, "echo FIRST_COMMAND_TOKEN_ABCDEF", settle_s=0.3)
    # Generate ~600 lines of noise on top.
    await _run_shell(
        t, pane_id, "awk 'BEGIN{for(i=0;i<600;i++) print \"noise_\" i}'", settle_s=1.5
    )
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
    )
    combined = (
        payload["current_observation"]["scrollback"]
        + payload["current_observation"]["visible"]
        + payload["rolling_summary"]
    )
    assert "FIRST_COMMAND_TOKEN_ABCDEF" in combined


async def test_ansi_visible_preserves_escape_codes(tmux_server, pane_id):
    """The visible capture must preserve ANSI codes (ansi=True is the default path)
    so the reasoner can see color state / cursor context."""
    t = TmuxClient(socket=tmux_server)
    # printf a colored token
    await _run_shell(
        t, pane_id, "printf '\\033[31mREDTOKEN\\033[0m\\n'", settle_s=0.3
    )
    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=AgentState(), action_history=[], goal="x"
    )
    visible = payload["current_observation"]["visible"]
    assert "REDTOKEN" in visible
    # An ANSI escape sequence should be present somewhere in visible.
    assert "\x1b[" in visible, "ANSI escapes stripped from visible capture"
