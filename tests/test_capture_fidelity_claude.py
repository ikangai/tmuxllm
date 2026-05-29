"""Interactive-CLI capture fidelity — Claude Code as the exemplar.

Sibling to `test_pane_capture_scenarios.py`. Where that file exercises busy
*shell* output (line-oriented, alt-screen pagers), this file exercises a
modern inline-redraw TUI: slash-command menus, the `@` file picker, the
input box, overlays, and (under `-m e2e`) streaming responses.

Guiding principle is the same: anything displayed in the pane during a
session must be recoverable by the reasoner via `build_rich_payload`. Each
test is one fidelity assertion; the count of passing tests is the metric.

Design: docs/plans/2026-05-29-interactive-cli-capture-fidelity-design.md

Fidelity metric — "100%":
    For a UI state, take a ground-truth plain `capture-pane -p` reference
    frame, ANSI-strip the built payload's clean sources (visible + scrollback),
    and assert every non-trivial content line of the reference appears in the
    payload. recall == 1.0 is the bar.

These tests drive the *real* `claude` binary (it is the exemplar the goal
names). They skip cleanly when `claude` is absent so CI without it stays
green. Token-free UI-state scenarios run under `-m tmux`; scenarios that
require a model turn are marked `e2e` and skipped by `-m "not e2e"`.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tmuxllm.payload import _ANSI_ESCAPE_RE, build_rich_payload
from tmuxllm.state import AgentState
from tmuxllm.tmux import TmuxClient

# Claude Code wants room — 80x24 cramps its UI and truncates menus. Use a
# realistic terminal size.
COLS, ROWS = 120, 40

# Footer text Claude Code's idle input box renders; our "the TUI booted" signal.
_BOOT_MARKERS = ("for shortcuts", "❯", "Claude Code")


def _have_claude() -> bool:
    return shutil.which("claude") is not None


pytestmark = pytest.mark.tmux


# ---------------------------------------------------------------------------
# Pane driving (raw tmux send-keys) is kept separate from capture-under-test
# (the real TmuxClient + build_rich_payload path). We drive the pane exactly
# as a human/agent would, and capture through the code we are validating.
# ---------------------------------------------------------------------------


def _tmux(socket: str, *args: str) -> str:
    return subprocess.check_output(["tmux", "-L", socket, *args]).decode()


def _send_text(socket: str, pane: str, text: str) -> None:
    # -l: literal, so '/', '@', '?' are typed, not interpreted as key names.
    subprocess.run(["tmux", "-L", socket, "send-keys", "-t", pane, "-l", text], check=True)


def _send_key(socket: str, pane: str, *keys: str) -> None:
    subprocess.run(["tmux", "-L", socket, "send-keys", "-t", pane, *keys], check=True)


def _capture_plain(socket: str, pane: str, scrollback: int = 0) -> str:
    args = ["capture-pane", "-p", "-t", pane]
    if scrollback:
        args += ["-S", f"-{scrollback}"]
    return _tmux(socket, *args)


def _settle(socket: str, pane: str, *, quiet_s: float = 0.5, timeout_s: float = 8.0) -> str:
    """Poll the plain frame until it stops changing for `quiet_s`. Returns the
    settled frame. Best-effort: returns the last frame on timeout (a spinner
    may never fully settle — that's itself a finding the caller can assert on)."""
    deadline = time.time() + timeout_s
    prev = _capture_plain(socket, pane)
    stable_since = time.time()
    while time.time() < deadline:
        time.sleep(0.1)
        cur = _capture_plain(socket, pane)
        if cur != prev:
            prev = cur
            stable_since = time.time()
        elif time.time() - stable_since >= quiet_s:
            return cur
    return prev


def _reset_input(socket: str, pane: str) -> None:
    """Return the input box to empty/closed using Ctrl-U only. Ctrl-U kills the
    line, which also closes the slash-command and `@`-file menus (both are tied
    to the input text). Deliberately avoids Escape: a double-Escape opens Claude
    Code's Rewind overlay (confirmed on 2.1.156). Idempotent; never submits."""
    _send_key(socket, pane, "C-u")
    time.sleep(0.15)
    _send_key(socket, pane, "C-u")
    _settle(socket, pane, quiet_s=0.3, timeout_s=3.0)


@pytest.fixture(scope="module")
def claude_pane() -> Iterator[tuple[str, str]]:
    """Boot the real `claude` TUI in an ephemeral tmux server. Module-scoped:
    UI-state tests never submit a prompt, so they don't mutate session state —
    each resets the input box first. Yields (socket, pane_id)."""
    if not _have_claude():
        pytest.skip("claude binary not on PATH")
    socket = f"tmuxllm-cc-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "tmux",
            "-L",
            socket,
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "t",
            "-x",
            str(COLS),
            "-y",
            str(ROWS),
        ],
        check=True,
    )
    pane = _tmux(socket, "display-message", "-p", "-t", "t", "#{pane_id}").strip()
    try:
        _send_text(socket, pane, "claude")
        _send_key(socket, pane, "Enter")
        deadline = time.time() + 30.0
        while time.time() < deadline:
            cap = _capture_plain(socket, pane)
            if any(m in cap for m in _BOOT_MARKERS):
                # Let the first paint finish so the input box is rendered.
                _settle(socket, pane, quiet_s=0.5, timeout_s=8.0)
                break
            time.sleep(0.25)
        else:
            pytest.skip(f"claude did not reach its prompt in 30s; frame:\n{cap}")
        yield socket, pane
    finally:
        with contextlib.suppress(Exception):
            _send_key(socket, pane, "C-u")
            time.sleep(0.1)
            _send_key(socket, pane, "C-c")
            time.sleep(0.1)
            _send_key(socket, pane, "C-c")
        subprocess.run(["tmux", "-L", socket, "kill-server"], check=False)
        sock_path = Path(f"/tmp/tmux-{os.getuid()}/{socket}")
        with contextlib.suppress(FileNotFoundError):
            sock_path.unlink()


# ---------------------------------------------------------------------------
# Fidelity helpers
# ---------------------------------------------------------------------------


def _strip(s: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", s)


def _clean_payload_text(payload: dict) -> str:
    """ANSI-stripped *clean* sources (visible + scrollback) — the high-fidelity
    text the LLM reads. Excludes raw pane_log (redraw noise)."""
    obs = payload["current_observation"]
    sb = obs["scrollback"]
    sb = sb if isinstance(sb, str) else ""
    return _strip(obs["visible"]) + "\n" + _strip(sb)


def _content_lines(frame: str) -> list[str]:
    """Non-blank rstripped lines of a plain reference frame."""
    return [ln.rstrip() for ln in frame.splitlines() if ln.strip()]


def assert_payload_covers_frame(
    payload: dict, reference_plain: str, *, min_ratio: float = 1.0
) -> None:
    """Assert the payload's clean sources (visible+scrollback) contain the
    content of a ground-truth plain frame.

    recall = (reference content lines present in payload text) / (total).
    Checks the clean sources only — the high-fidelity text the LLM reads."""
    text = _clean_payload_text(payload)
    ref = _content_lines(reference_plain)
    if not ref:
        return
    missing = [ln for ln in ref if ln not in text]
    recall = 1.0 - len(missing) / len(ref)
    assert recall >= min_ratio, (
        f"capture recall {recall:.3f} < {min_ratio} ({len(missing)}/{len(ref)} "
        f"reference lines missing from payload [clean]). First missing:\n"
        + "\n".join(f"  | {ln!r}" for ln in missing[:8])
    )


async def _build(socket: str, pane: str) -> dict:
    t = TmuxClient(socket=socket)
    return await build_rich_payload(
        tmux=t, pane=pane, state=AgentState(), action_history=[], goal="capture-fidelity"
    )


# ---------------------------------------------------------------------------
# Token-free UI-state scenarios  (-m tmux)
# ---------------------------------------------------------------------------


async def test_boot_banner_recoverable(claude_pane):
    """The Claude Code boot banner / identity must be in the payload."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    assert "Claude Code" in text, f"banner not captured. visible:\n{text[:1500]}"


def _slash_tokens(frame: str) -> list[str]:
    """Command tokens (`/name`, `/ns:name`) at the start of a rendered line."""
    out = []
    for ln in frame.splitlines():
        m = re.match(r"(/[\w:-]+)", ln.strip())
        if m:
            out.append(m.group(1))
    return out


async def test_slash_menu_recoverable(claude_pane):
    """Typing '/' opens the slash-command menu; EVERY command token rendered in
    the menu window must be captured (100% recall of what's on screen). The
    menu is a scrollable list — only the rendered window is on screen, so we
    derive the expectation from the ground-truth frame, not a hardcoded guess.
    This is the headline scenario from the goal."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "/")
    ref = _settle(socket, pane, quiet_s=0.5, timeout_s=6.0)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    expected = _slash_tokens(ref)
    _reset_input(socket, pane)
    assert len(expected) >= 5, f"slash menu didn't open as expected; frame:\n{ref}"
    missing = [t for t in expected if t not in text]
    assert not missing, (
        f"slash menu under-captured: {len(missing)}/{len(expected)} tokens missing "
        f"from payload: {missing}\nvisible:\n{text[:2000]}"
    )


async def test_slash_menu_filtered_recoverable(claude_pane):
    """A filtered slash query ('/conf') must still capture the match."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "/conf")
    _settle(socket, pane, quiet_s=0.5, timeout_s=6.0)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    _reset_input(socket, pane)
    assert "/config" in text, f"filtered '/conf' did not capture /config:\n{text[:1500]}"


async def test_at_file_picker_recoverable(claude_pane):
    """The '@' file picker must surface cwd files. The pane's cwd is the repo
    root, which contains CLAUDE.md."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "@CLAU")
    _settle(socket, pane, quiet_s=0.5, timeout_s=6.0)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    _reset_input(socket, pane)
    assert "CLAUDE" in text, f"@ file picker did not capture CLAUDE.md:\n{text[:1500]}"


async def test_input_box_text_recoverable(claude_pane):
    """Typed input must be captured verbatim from the input box."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    token = "FIDELITY_INPUT_TOKEN_QWERTY_42"
    _send_text(socket, pane, token)
    _settle(socket, pane, quiet_s=0.4, timeout_s=5.0)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    _reset_input(socket, pane)
    assert token in text, f"input box text not captured:\n{text[:1500]}"


async def test_shortcuts_overlay_recoverable(claude_pane):
    """'?' on an empty prompt opens the multi-column shortcuts overlay (a modal,
    structurally like a permission/selection box). Its content must be captured
    at 100% recall — proving arbitrary modal overlays are faithfully captured."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "?")
    ref = _settle(socket, pane, quiet_s=0.5, timeout_s=6.0)
    payload = await _build(socket, pane)
    text = _clean_payload_text(payload)
    _reset_input(socket, pane)
    # Anchor: confirm it's actually the shortcuts overlay, then full-frame recall.
    anchors = ["for shell mode", "for commands", "for file paths"]
    assert any(a in text for a in anchors), f"'?' overlay not captured:\n{text[-1500:]}"
    assert_payload_covers_frame(payload, ref, min_ratio=1.0)


async def test_full_frame_recall_on_slash_menu(claude_pane):
    """100% recall: the built payload's clean text must cover the entire
    ground-truth plain frame of the open slash menu (no mangling/truncation)."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "/")
    settled = _settle(socket, pane, quiet_s=0.6, timeout_s=6.0)
    payload = await _build(socket, pane)
    # `settled` is the ground-truth plain reference, captured immediately
    # before the payload — a static menu doesn't animate between the two.
    assert_payload_covers_frame(payload, settled, min_ratio=1.0)
    _reset_input(socket, pane)


# ---------------------------------------------------------------------------
# Model-turn scenarios  (-m e2e ; skipped by -m "not e2e")
# ---------------------------------------------------------------------------


@pytest.mark.e2e
async def test_streaming_response_recoverable(claude_pane):
    """A completed model response must be recoverable from the payload."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "Reply with exactly this token and nothing else: PONG_FIDELITY_9Z")
    _send_key(socket, pane, "Enter")
    # Wait for the turn to finish: settle with a generous quiet window so the
    # spinner stops and the final answer is painted.
    _settle(socket, pane, quiet_s=1.5, timeout_s=60.0)
    payload = await _build(socket, pane)
    # Must be in the CLEAN sources (visible+scrollback) the LLM reads — not
    # merely buried in the redraw-noisy raw pane_log.
    text = _clean_payload_text(payload)
    assert "PONG_FIDELITY_9Z" in text, f"response not captured in clean sources:\n{text[-2000:]}"


@pytest.mark.e2e
async def test_response_survives_scrollback(claude_pane):
    """After a follow-up prompt scrolls the first answer up, it must remain
    recoverable from the payload's history (scrollback)."""
    socket, pane = claude_pane
    _reset_input(socket, pane)
    _send_text(socket, pane, "Reply with exactly: SCROLLBACK_TOKEN_7Q")
    _send_key(socket, pane, "Enter")
    _settle(socket, pane, quiet_s=1.5, timeout_s=60.0)
    _send_text(socket, pane, "Reply with exactly: SECOND_TURN_TOKEN_3W")
    _send_key(socket, pane, "Enter")
    _settle(socket, pane, quiet_s=1.5, timeout_s=60.0)
    payload = await _build(socket, pane)
    # The first answer must survive in CLEAN history (visible+scrollback), not
    # only in the raw redraw log.
    text = _clean_payload_text(payload)
    assert "SCROLLBACK_TOKEN_7Q" in text, (
        f"first answer lost from clean history after scroll:\n{text[-2500:]}"
    )
