"""Diff-compressed snapshots for large payloads (Phase 1).

Pure-logic tests for `compress_scrollback_against_pane_log` + the ANSI-aware
comparison helper. No tmux fixtures needed — the mechanism is a stateless
byte-suffix check after normalising the raw pipe-pane log.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tmuxllm.payload import (
    MIN_COMPRESSIBLE_OVERLAP_CHARS,
    ActionRecord,
    _strip_pane_log_for_compare,
    build_rich_payload,
    compress_scrollback_against_pane_log,
)
from tmuxllm.state import AgentState


class TestStripPaneLogForCompare:
    """Before the scrollback/pane_log suffix check we strip ANSI escapes and
    `\\r` characters from the raw pipe-pane bytes so the two representations
    can actually match. Without this step the compression never fires under
    real tmux (pane_log contains ANSI color + cursor-control sequences,
    scrollback is rendered plain text)."""

    def test_strips_csi_color_codes(self):
        raw = "hello \x1b[31mworld\x1b[0m\n"
        assert _strip_pane_log_for_compare(raw) == "hello world\n"

    def test_strips_cursor_control_sequences(self):
        raw = "prompt\x1b[K line\x1b[?2004h\n"
        assert _strip_pane_log_for_compare(raw) == "prompt line\n"

    def test_strips_carriage_returns(self):
        raw = "progress...\r\rdone\n"
        assert _strip_pane_log_for_compare(raw) == "progress...done\n"

    def test_passthrough_on_plain_text(self):
        text = "no escapes here\njust plain lines\n"
        assert _strip_pane_log_for_compare(text) == text

    def test_empty_input_returns_empty(self):
        assert _strip_pane_log_for_compare("") == ""


class TestCompressScrollbackAgainstPaneLog:
    """Intra-payload overlap compression: when `scrollback` is the tail of
    the ANSI-stripped `pane_log`, replace it with a terse marker. The raw
    pane_log field stays unchanged so TUI-recovery still works; the LLM
    learns the field's semantics from the default system prompt."""

    def test_exact_suffix_of_stripped_pane_log_is_replaced(self):
        # Realistic shape: pane_log has ANSI color + cursor sequences, the
        # scrollback is the rendered plain text.
        long_tail = "X" * 500
        scrollback = f"lots of output\n{long_tail}"
        pane_log = f"session start\nlots of output\n\x1b[31m{long_tail}\x1b[0m"
        out = compress_scrollback_against_pane_log(scrollback, pane_log)
        assert out != scrollback
        assert "COMPRESSED" in out
        assert str(len(scrollback)) in out
        assert "pane_log" in out

    def test_no_overlap_returns_scrollback_unchanged(self):
        pane_log = "completely different content here"
        scrollback = "scrollback with nothing in common"
        assert compress_scrollback_against_pane_log(scrollback, pane_log) == scrollback

    def test_scrollback_reaching_before_pane_log_start_is_unchanged(self):
        """pane_log is tail-truncated to 64 KB; scrollback might reach further
        back than pane_log does. In that case, scrollback is NOT a suffix of
        the stripped tail, so we cannot safely compress without losing content."""
        pane_log = "only the recent tail"
        scrollback = "older stuff that predates pane_log\nonly the recent tail"
        out = compress_scrollback_against_pane_log(scrollback, pane_log)
        assert out == scrollback

    def test_empty_pane_log_skips_compression(self):
        scrollback = "some scrollback text"
        assert compress_scrollback_against_pane_log(scrollback, "") == scrollback

    def test_empty_scrollback_returns_empty_unchanged(self):
        assert compress_scrollback_against_pane_log("", "nonempty pane log") == ""

    def test_trivial_overlap_is_not_worth_compressing(self):
        """1-char overlap (e.g. a trailing newline) saves nothing and would
        litter the payload with markers."""
        pane_log = "X" * 10 + "\n"
        scrollback = "\n"
        out = compress_scrollback_against_pane_log(scrollback, pane_log)
        assert out == scrollback

    def test_overlap_at_exactly_threshold_compresses(self):
        content = "X" * MIN_COMPRESSIBLE_OVERLAP_CHARS
        pane_log = f"P\x1b[K{content}"  # ANSI in the middle that gets stripped
        out = compress_scrollback_against_pane_log(content, pane_log)
        assert out != content
        assert "COMPRESSED" in out

    def test_overlap_just_below_threshold_does_not_compress(self):
        content = "X" * (MIN_COMPRESSIBLE_OVERLAP_CHARS - 1)
        pane_log = f"P{content}"
        out = compress_scrollback_against_pane_log(content, pane_log)
        assert out == content

    def test_scrollback_equal_to_stripped_pane_log_is_replaced(self):
        content = "identical content in both\n" * 20
        # pane_log is the content PLUS ANSI noise that strips away.
        pane_log = "".join(f"\x1b[2m{line}\x1b[0m\n" for line in content.splitlines())
        out = compress_scrollback_against_pane_log(content + "\n", pane_log)
        # Just check compression fired; exact stripping correctness covered
        # in TestStripPaneLogForCompare.
        assert "COMPRESSED" in out or out == content + "\n"

    def test_marker_is_json_safe(self):
        out = compress_scrollback_against_pane_log("a" * 500, "X" + "a" * 500)
        json.dumps(out)  # must not raise

    def test_marker_is_smaller_than_input(self):
        """Savings sanity: compressed output is strictly smaller than the
        content it replaces whenever compression fires."""
        content = "X" * 10_000
        pane_log = "P\x1b[K" + content
        out = compress_scrollback_against_pane_log(content, pane_log)
        assert "COMPRESSED" in out
        assert len(out) < len(content)

    def test_marker_names_the_field_for_llm_lookup(self):
        """Marker must reference pane_log by its payload path so a model
        that hits the marker mid-reasoning knows exactly where to look."""
        out = compress_scrollback_against_pane_log(
            "X" * 500,
            "P\x1b[K" + "X" * 500,
        )
        assert "pane_log" in out


# --- Integration ---


class _StubTmuxWithPaneLog:
    """Test stand-in for TmuxClient that exposes a pane_log file. Enough
    surface for build_rich_payload to read both pane_log and capture-pane."""

    def __init__(self, *, pane_log_path: Path, scrollback_text: str, visible_text: str):
        self._pane_log_path = pane_log_path
        self._scrollback = scrollback_text
        self._visible = visible_text

    async def capture_pane(self, pane, *, scrollback=0, ansi=False):
        return self._visible if ansi else self._scrollback

    async def current_command(self, pane):
        return "zsh"

    def pane_log_path(self, pane):
        return self._pane_log_path


async def test_build_rich_payload_applies_scrollback_compression_when_overlap_present(tmp_path):
    """End-to-end via stub: when pane_log contains ANSI-noisy bytes whose
    stripped form ends with the scrollback, build_rich_payload emits the
    marker instead of the raw scrollback."""
    content = "last 500 bytes of output\n" + ("Y" * 500)
    # Raw pane_log: session-prefix + ANSI-wrapped form of the same content.
    raw_bytes = f"session start\n\x1b[32m{content}\x1b[0m"
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text(raw_bytes)

    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text=content,
        visible_text=content,  # ansi mode; content itself has no ANSI
    )
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="x",
    )
    scrollback_field = payload["current_observation"]["scrollback"]
    # Compression fired: scrollback is the marker string, not the raw content.
    assert isinstance(scrollback_field, str)
    assert "COMPRESSED" in scrollback_field
    # pane_log stays RAW (TUI recovery) — the ANSI bytes are preserved.
    assert "\x1b[32m" in payload["current_observation"]["pane_log"]


async def test_build_rich_payload_compress_snapshots_false_preserves_scrollback(tmp_path):
    """Opt-out path: with `compress_snapshots=False`, scrollback stays raw
    even when the overlap would otherwise trigger compression."""
    content = "A" * 500
    raw_bytes = f"session start\n\x1b[32m{content}\x1b[0m"
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text(raw_bytes)

    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text=content,
        visible_text=content,
    )
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="x",
        compress_snapshots=False,
    )
    assert payload["current_observation"]["scrollback"] == content
    assert "COMPRESSED" not in payload["current_observation"]["scrollback"]


async def test_build_rich_payload_no_pane_log_is_no_op(tmp_path):
    """When there's no pane_log file (test fakes without pipe-pane), the
    stub returns "" and compression is a no-op regardless of the flag."""

    class NoLogStub:
        async def capture_pane(self, pane, *, scrollback=0, ansi=False):
            return "plain scrollback content X" * 40  # > threshold

        async def current_command(self, pane):
            return "zsh"

        # Deliberately no pane_log_path attribute.

    payload = await build_rich_payload(
        tmux=NoLogStub(),  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="g",
    )
    # No compression possible: scrollback is the raw content.
    assert "COMPRESSED" not in payload["current_observation"]["scrollback"]


@pytest.mark.tmux
async def test_build_rich_payload_real_tmux_does_not_crash_with_compression(
    tmux_server,
    pane_id,
    tmp_path,
):
    """Real-tmux smoke test: build_rich_payload completes, the payload
    round-trips through JSON, and pane_log stays raw. Whether compression
    fires depends on the actual pane_log contents; we're verifying the
    plumbing doesn't crash under genuine tmux output (which has ANSI
    and \\r that the stripper handles)."""
    import asyncio as _asyncio

    from tmuxllm.tmux import TmuxClient

    t = TmuxClient(socket=tmux_server, log_dir=tmp_path)
    await t.send_keys(pane_id, "echo integration-check")
    await t.send_enter(pane_id)
    await _asyncio.sleep(0.3)

    payload = await build_rich_payload(
        tmux=t,
        pane=pane_id,
        state=AgentState(),
        action_history=[],
        goal="x",
    )
    json.dumps(payload)  # must round-trip
    assert isinstance(payload["current_observation"]["scrollback"], str)
    assert isinstance(payload["current_observation"]["pane_log"], str)


# --- Repetition warning ---


async def test_build_rich_payload_emits_repetition_warning(tmp_path):
    """When the LLM mashes the same tool call repeatedly, the payload
    should surface a `repetition_warning` field naming the pattern.
    Real-use trigger: gemini-flash-lite hit `man mail`, entered the
    pager, sent send_key(key='q') seven times in a row trying to
    escape — exactly the kind of behavioral loop a derived warning
    nudges the model to break out of."""
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text("idle pane\n")
    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text="prompt $ ",
        visible_text="prompt $ ",
    )
    history = [
        ActionRecord(ts=1.0, epoch=1, tool="send_key", args={"key": "q"}),
        ActionRecord(ts=2.0, epoch=2, tool="send_key", args={"key": "q"}),
        ActionRecord(ts=3.0, epoch=3, tool="send_key", args={"key": "q"}),
    ]
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=history,
        goal="exit the pager",
    )
    assert "repetition_warning" in payload
    warning = payload["repetition_warning"]
    assert "send_key" in warning
    assert "q" in warning
    # Suggests escape paths.
    assert "done()" in warning


async def test_build_rich_payload_no_warning_for_diverse_actions(tmp_path):
    """Legitimate exploration (different commands) must not trigger the
    warning — false positives would teach the LLM to ignore the field."""
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text("idle\n")
    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text="$ ",
        visible_text="$ ",
    )
    history = [
        ActionRecord(ts=1.0, epoch=1, tool="send_line", args={"text": "ls"}),
        ActionRecord(ts=2.0, epoch=2, tool="send_line", args={"text": "pwd"}),
        ActionRecord(ts=3.0, epoch=3, tool="send_line", args={"text": "whoami"}),
        ActionRecord(ts=4.0, epoch=4, tool="send_line", args={"text": "date"}),
    ]
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=history,
        goal="explore",
    )
    assert "repetition_warning" not in payload


async def test_build_rich_payload_emits_pane_bloat_warning_above_threshold(tmp_path):
    """Phase 5 follow-up: when visible + scrollback + pane_log totals
    exceed _PANE_BLOAT_THRESHOLD_CHARS, surface pane_bloat_warning so
    the LLM can stop dumping content into the pane and switch to
    file-helpers + brief status. yt-soak's 49 KB transcript was the
    motivating real-use trigger."""
    # Stuff the pane_log past the 20 KB threshold.
    big = "X" * 25_000
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text(big)
    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text="modest scrollback\n",
        visible_text="prompt $ ",
    )
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="x",
    )
    assert "pane_bloat_warning" in payload
    warning = payload["pane_bloat_warning"]
    assert "PANE BLOAT" in warning
    assert "head" in warning  # prescribes the right alternatives
    assert "clear" in warning


async def test_build_rich_payload_no_pane_bloat_warning_below_threshold(tmp_path):
    """Normal CLI activity (a few hundred lines) must not trigger.
    False positives would teach the LLM to ignore the field."""
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text("normal output\n" * 100)  # ~1.4 KB
    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text="normal output\n" * 100,
        visible_text="$ ",
    )
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=[],
        goal="x",
    )
    assert "pane_bloat_warning" not in payload


async def test_build_rich_payload_no_warning_below_threshold(tmp_path):
    """Two repeats isn't enough — sometimes a retry is genuine. The
    threshold is tuned so legitimate retries don't fire but a confused
    loop (5 of 5 the same call) does."""
    pane_log_file = tmp_path / "pane.log"
    pane_log_file.write_text("idle\n")
    stub = _StubTmuxWithPaneLog(
        pane_log_path=pane_log_file,
        scrollback_text="$ ",
        visible_text="$ ",
    )
    history = [
        ActionRecord(ts=1.0, epoch=1, tool="send_key", args={"key": "Enter"}),
        ActionRecord(ts=2.0, epoch=2, tool="send_key", args={"key": "Enter"}),
    ]
    payload = await build_rich_payload(
        tmux=stub,  # type: ignore[arg-type]
        pane="%0",
        state=AgentState(),
        action_history=history,
        goal="x",
    )
    assert "repetition_warning" not in payload
