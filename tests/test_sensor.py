import asyncio
import socket

import pytest

from tmuxllm.events import Kind
from tmuxllm.sensor import HookListener, Poller
from tmuxllm.tmux import TmuxClient


async def test_listener_receives_activity(short_tmp):
    sock_path = short_tmp / "agent.sock"
    received: list = []

    listener = HookListener(str(sock_path), on_event=received.append)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    s.sendall(b"activity %0\n")
    s.close()

    # Poll up to 1s for the event to arrive.
    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and not received:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    listener.stop()
    await asyncio.wait_for(task, timeout=1.0)

    assert len(received) == 1
    kind, pane = received[0]
    assert kind is Kind.ACTIVITY
    assert pane == "%0"


async def test_listener_handles_silence_and_bell(short_tmp):
    sock_path = short_tmp / "agent.sock"
    received: list = []

    listener = HookListener(str(sock_path), on_event=received.append)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()

    for msg in (b"silence %1\n", b"bell %2\n"):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.connect(str(sock_path))
        s.sendall(msg)
        s.close()

    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and len(received) < 2:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    listener.stop()
    await asyncio.wait_for(task, timeout=1.0)

    kinds = {k for k, _ in received}
    assert Kind.SILENCE in kinds
    assert Kind.BELL in kinds


async def test_listener_ignores_malformed_lines(short_tmp):
    sock_path = short_tmp / "agent.sock"
    received: list = []
    listener = HookListener(str(sock_path), on_event=received.append)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    # Bad: only one token; then an unknown kind; then a valid one.
    s.sendall(b"bogus\nnotakind %3\nactivity %4\n")
    s.close()

    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and not received:  # noqa: ASYNC110
        await asyncio.sleep(0.01)

    listener.stop()
    await asyncio.wait_for(task, timeout=1.0)

    assert len(received) == 1
    assert received[0] == (Kind.ACTIVITY, "%4")


async def test_listener_socket_is_private_on_bind(short_tmp):
    """The hook socket must be 0o600 before any other process could have
    observed a wider mode. umask(0o077) around bind() closes the microwindow;
    verify the final mode is 0o600. Design §8 security docs."""
    import os

    sock_path = short_tmp / "agent.sock"
    listener = HookListener(str(sock_path), on_event=lambda _: None)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()
    mode = os.stat(str(sock_path)).st_mode & 0o777
    listener.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert mode == 0o600, f"socket mode must be 0o600, got {oct(mode)}"


async def test_listener_stop_is_clean(short_tmp):
    """Starting then stopping immediately must not leave the task hanging."""
    sock_path = short_tmp / "agent.sock"
    listener = HookListener(str(sock_path), on_event=lambda _: None)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()
    listener.stop()
    await asyncio.wait_for(task, timeout=1.0)


async def test_listener_closes_server_if_startup_fails_after_bind(short_tmp, monkeypatch):
    """If anything in setup raises AFTER start_unix_server succeeds, the server
    must still be closed so we don't leak the bound socket + fd."""
    sock_path = short_tmp / "agent.sock"
    listener = HookListener(str(sock_path), on_event=lambda _: None)

    # Force os.chmod (called right after bind) to fail.
    def broken_chmod(path, mode):
        raise PermissionError(f"simulated: {path}")

    import tmuxllm.sensor as sensor_mod

    monkeypatch.setattr(sensor_mod.os, "chmod", broken_chmod)

    task = asyncio.create_task(listener.run())
    with pytest.raises(PermissionError):
        await asyncio.wait_for(task, timeout=1.0)

    # Server must not be left serving.
    assert listener._server is None or not listener._server.is_serving()


# --- Poller tests ---


@pytest.mark.tmux
async def test_poller_detects_cmd_change(tmux_server, pane_id):
    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=0.05,
        on_event=events.append,
    )
    task = asyncio.create_task(poller.run())
    # Let the poller take an initial snapshot.
    await asyncio.sleep(0.15)
    # Start a blocking command in the pane.
    await t.send_keys(pane_id, "sleep 1")
    await t.send_enter(pane_id)
    # Poll for a change event.
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        if any(ev.kind in (Kind.CMD_CHANGE, Kind.TOOL_STARTED) for ev in events):
            break
        await asyncio.sleep(0.02)
    poller.stop()
    await asyncio.wait_for(task, timeout=2.0)

    kinds = [ev.kind for ev in events]
    assert Kind.TOOL_STARTED in kinds or Kind.CMD_CHANGE in kinds


@pytest.mark.tmux
async def test_poller_emits_alt_screen_change(tmux_server, pane_id):
    """Entering the alternate-screen buffer is a semantically meaningful event
    (TUI launched). Poller emits ALT_SCREEN_CHANGE as HIGH — like CMD_CHANGE,
    the transition itself is a wake-worthy signal. The in-TUI ACTIVITY drips
    still flow to the bucket; weight × leak × watchdog decides whether they
    amount to 'something' over time."""
    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=0.05,
        on_event=events.append,
    )
    task = asyncio.create_task(poller.run())
    # Let Poller capture the initial (alt-off) snapshot.
    await asyncio.sleep(0.15)
    await t.send_keys(pane_id, "tput smcup")
    await t.send_enter(pane_id)
    # Wait for the entry transition to propagate.
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        if any(ev.kind is Kind.ALT_SCREEN_CHANGE for ev in events):
            break
        await asyncio.sleep(0.02)

    # Exit transition must also emit (alternate_on: True → False). Without it
    # the LLM would miss the "TUI closed, back to shell" signal that closes
    # the bracket the entry event opens.
    await t.send_keys(pane_id, "tput rmcup")
    await t.send_enter(pane_id)
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        alts = [ev for ev in events if ev.kind is Kind.ALT_SCREEN_CHANGE]
        if len(alts) >= 2:
            break
        await asyncio.sleep(0.02)
    poller.stop()
    await asyncio.wait_for(task, timeout=2.0)

    alts = [ev for ev in events if ev.kind is Kind.ALT_SCREEN_CHANGE]
    assert len(alts) >= 2, f"expected enter+exit ALT_SCREEN_CHANGE, got {len(alts)}"
    assert alts[0].payload.get("alternate_on") is True
    assert alts[-1].payload.get("alternate_on") is False


@pytest.mark.tmux
async def test_poller_does_not_emit_alt_screen_change_on_initial_read(tmux_server, pane_id):
    """The first snapshot has no prior state to compare against; emitting an
    ALT_SCREEN_CHANGE on startup would produce a spurious wake every time the
    pipeline spins up. Same invariant as CMD_CHANGE's first-snapshot suppression."""
    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=0.02,
        on_event=events.append,
    )
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.15)
    poller.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert not any(ev.kind is Kind.ALT_SCREEN_CHANGE for ev in events)


@pytest.mark.tmux
async def test_poller_ignores_failed_tpgid_reads(monkeypatch, tmux_server, pane_id):
    """When _read_tpgid returns -1 (ps hiccup) after a valid read, no event is emitted."""
    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=0.02,
        on_event=events.append,
    )

    # Sequence: real → -1 → real. Old logic would emit TOOL_STARTED(tpgid=-1)
    # on the second read.
    responses = iter([shell_pid, -1, shell_pid, shell_pid, shell_pid])

    async def fake_read_tpgid(_tty: str) -> int:
        try:
            return next(responses)
        except StopIteration:
            return shell_pid

    monkeypatch.setattr(poller, "_read_tpgid", fake_read_tpgid)

    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.2)  # several iterations
    poller.stop()
    await asyncio.wait_for(task, timeout=1.0)

    spurious = [ev for ev in events if ev.payload.get("tpgid") == -1]
    assert spurious == [], f"spurious events from -1 read: {spurious}"


# --- PANE_DEAD emission (§8 known risk #5) ---


async def test_poller_emits_pane_dead_on_cmd_query_failure():
    """When tmux starts failing queries for the pane (pane killed, tmux server
    crash, whatever), Poller must emit PANE_DEAD and return cleanly — not let
    the TmuxError bubble out and crash the pipeline's TaskGroup."""
    from tmuxllm.tmux import TmuxError

    events: list = []

    class DyingTmux:
        async def pane_tty(self, pane: str) -> str:
            return "/dev/ttys999"

        async def pane_flags(self, pane: str):
            raise TmuxError(("display-message",), exit_code=1, stderr="can't find pane")

    poller = Poller(
        tmux=DyingTmux(),  # type: ignore[arg-type]
        pane="%0",
        shell_pid=123,
        on_event=events.append,
        interval_s=0.01,
    )

    # tpgid read would also fail for a non-existent tty; short-circuit it.
    async def _fake_tpgid(_tty: str) -> int:
        return -1

    poller._read_tpgid = _fake_tpgid  # type: ignore[method-assign]
    await asyncio.wait_for(poller.run(), timeout=1.0)

    assert any(ev.kind is Kind.PANE_DEAD for ev in events), (
        f"expected PANE_DEAD event, got kinds={[e.kind for e in events]}"
    )
    pd = next(ev for ev in events if ev.kind is Kind.PANE_DEAD)
    assert pd.payload.get("pane") == "%0"


async def test_poller_emits_pane_dead_on_startup_failure():
    """Edge case: the pane is already dead when we start polling (user passed
    a stale pane_id, or tmux went away between agent setup and poll start).
    Poller must still emit PANE_DEAD and return rather than leaking TmuxError."""
    from tmuxllm.tmux import TmuxError

    events: list = []

    class DeadTmux:
        async def pane_tty(self, pane: str) -> str:
            raise TmuxError(("display-message",), exit_code=1, stderr="can't find pane")

        async def pane_flags(self, pane: str):
            raise TmuxError(("display-message",), exit_code=1, stderr="can't find pane")

    poller = Poller(
        tmux=DeadTmux(),  # type: ignore[arg-type]
        pane="%0",
        shell_pid=123,
        on_event=events.append,
        interval_s=0.01,
    )
    await asyncio.wait_for(poller.run(), timeout=1.0)
    assert any(ev.kind is Kind.PANE_DEAD for ev in events)


async def test_poller_emits_pane_dead_exactly_once():
    """A dead pane shouldn't emit a flood of PANE_DEAD events. Poller returns
    after the first emission."""
    from tmuxllm.tmux import TmuxError

    events: list = []

    class DeadTmux:
        async def pane_tty(self, pane: str) -> str:
            raise TmuxError(("display-message",), exit_code=1)

        async def pane_flags(self, pane: str):
            raise TmuxError(("display-message",), exit_code=1)

    poller = Poller(
        tmux=DeadTmux(),  # type: ignore[arg-type]
        pane="%0",
        shell_pid=123,
        on_event=events.append,
        interval_s=0.01,
    )
    await asyncio.wait_for(poller.run(), timeout=1.0)
    pd_events = [ev for ev in events if ev.kind is Kind.PANE_DEAD]
    assert len(pd_events) == 1, f"expected exactly one PANE_DEAD, got {len(pd_events)}"


@pytest.mark.tmux
async def test_poller_emits_pane_dead_when_real_pane_killed(tmux_server, pane_id):
    """Integration test: kill the pane mid-poll and verify PANE_DEAD emits."""
    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=0.05,
        on_event=events.append,
    )
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.1)
    # Kill the only pane; the session dies with it.
    kill = await asyncio.create_subprocess_exec(
        "tmux",
        "-L",
        tmux_server,
        "kill-pane",
        "-t",
        pane_id,
    )
    await kill.wait()
    # Poller should exit on its own within a few intervals.
    await asyncio.wait_for(task, timeout=2.0)
    assert any(ev.kind is Kind.PANE_DEAD for ev in events)


@pytest.mark.tmux
async def test_poller_stop_is_clean(tmux_server, pane_id):
    """Stop mid-interval must return quickly."""
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(
        tmux=t,
        pane=pane_id,
        shell_pid=shell_pid,
        interval_s=1.0,  # long interval; stop should short-circuit it
        on_event=lambda _: None,
    )
    task = asyncio.create_task(poller.run())
    await asyncio.sleep(0.05)
    poller.stop()
    await asyncio.wait_for(task, timeout=1.5)


# --- RegexScanner tests ---


async def test_regex_pass_emits_pattern_match():
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "Please enter sudo Password: "

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    kinds = [e.kind for e in events]
    assert Kind.PATTERN_MATCH in kinds
    match_event = next(e for e in events if e.kind is Kind.PATTERN_MATCH)
    assert match_event.payload["name"] == "password"


async def test_regex_pass_debounces():
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    calls = 0

    async def fake_capture() -> str:
        nonlocal calls
        calls += 1
        return "error: boom"

    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=lambda _: None, min_interval_s=0.1
    )
    await scanner.scan_once()
    # Second call within debounce window should no-op.
    await scanner.scan_once()
    assert calls == 1


async def test_regex_pass_scans_again_after_interval():
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    calls = 0

    async def fake_capture() -> str:
        nonlocal calls
        calls += 1
        return "error: boom"

    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=lambda _: None, min_interval_s=0.02
    )
    await scanner.scan_once()
    await asyncio.sleep(0.05)
    await scanner.scan_once()
    assert calls == 2


async def test_regex_pass_no_event_without_match():
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "just some harmless output\n"

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    assert events == []


async def test_regex_pass_propagates_priority_to_event_payload():
    """Priority patterns (password) must mark their PATTERN_MATCH event payload
    so AgentState can set the priority flag that lets the reasoner bypass
    settling (§8 fast-password-echo)."""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "Please enter sudo Password: "

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    match_event = next(e for e in events if e.payload.get("name") == "password")
    assert match_event.payload.get("priority") is True


def _yn_only_patterns():
    """Test fixture: a single non-priority interactive pattern. Used to
    exercise scanner edge-trigger semantics without depending on which
    informational patterns ship in DEFAULT_PATTERNS."""
    import re as _re

    from tmuxllm.classifier import Pattern

    return (Pattern("yn_prompt", _re.compile(r"\[y/N\]", _re.IGNORECASE)),)


async def test_regex_pass_does_not_re_emit_for_unchanged_match():
    """Real-use bug, archived: a sticky HIGH-tier pattern in pane scroll-
    back was firing PATTERN_MATCH on every scan at up to 10 Hz,
    starving wait_for_settling. Two complementary fixes landed:
      1. Edge-trigger in RegexScanner — only emit on transitions
         (this test covers it).
      2. Demote informational patterns (error/fatal/perm_denied) out
         of DEFAULT_PATTERNS entirely — see classifier.py docstring."""
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "Continue? [y/N] "

    scanner = RegexScanner(
        _yn_only_patterns(),
        capture=fake_capture,
        on_event=events.append,
        min_interval_s=0.0,
    )
    await scanner.scan_once()
    await scanner.scan_once()
    await scanner.scan_once()
    await scanner.scan_once()

    yn_events = [e for e in events if e.payload.get("name") == "yn_prompt"]
    assert len(yn_events) == 1, (
        f"sticky pattern should fire exactly once across repeated scans; "
        f"got {len(yn_events)} events"
    )


async def test_regex_pass_re_emits_when_sample_changes():
    """If the matched line changes (e.g. a fresh prompt scrolled into
    view), the scanner should emit a new event — a real transition
    the LLM hasn't seen yet."""
    from tmuxllm.sensor import RegexScanner

    events: list = []
    captures = iter(
        [
            "first prompt: Continue? [y/N]",
            "first prompt: Continue? [y/N]",  # unchanged → no new event
            "second prompt: Replace? [y/N]",  # different sample → new event
        ],
    )

    async def fake_capture() -> str:
        return next(captures)

    scanner = RegexScanner(
        _yn_only_patterns(),
        capture=fake_capture,
        on_event=events.append,
        min_interval_s=0.0,
    )
    await scanner.scan_once()
    await scanner.scan_once()
    await scanner.scan_once()

    yn_events = [e for e in events if e.payload.get("name") == "yn_prompt"]
    assert len(yn_events) == 2, "should emit on first appearance + on sample change"
    assert "Continue" in yn_events[0].payload["sample"]
    assert "Replace" in yn_events[1].payload["sample"]


async def test_regex_pass_re_emits_after_pattern_clears_and_returns():
    """If the pattern disappears from the pane and returns later, that's
    a fresh transition — emit again."""
    from tmuxllm.sensor import RegexScanner

    events: list = []
    captures = iter(
        [
            "Continue? [y/N]",
            "all clear",  # pattern disappears
            "Continue? [y/N]",  # same text, but absent in between → fresh transition
        ],
    )

    async def fake_capture() -> str:
        return next(captures)

    scanner = RegexScanner(
        _yn_only_patterns(),
        capture=fake_capture,
        on_event=events.append,
        min_interval_s=0.0,
    )
    await scanner.scan_once()
    await scanner.scan_once()
    await scanner.scan_once()

    yn_events = [e for e in events if e.payload.get("name") == "yn_prompt"]
    assert len(yn_events) == 2, "absent → present transitions must re-emit"


async def test_regex_pass_non_priority_events_have_priority_false():
    """yn_prompt is non-priority — it doesn't bypass settling, just signals
    the agent to attend to a waiting prompt."""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "Continue? [y/N] "

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    yn_event = next(e for e in events if e.payload.get("name") == "yn_prompt")
    assert yn_event.payload.get("priority") is False


async def test_regex_pass_debounce_survives_wallclock_jump(monkeypatch):
    """Wall-clock jumping backward (NTP resync) must NOT stall scans."""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    calls = 0

    async def fake_capture() -> str:
        nonlocal calls
        calls += 1
        return "error: boom"

    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=lambda _: None, min_interval_s=0.02
    )
    await scanner.scan_once()
    # Simulate NTP pulling wall-clock back by 1 hour AFTER the scan.
    import tmuxllm.sensor as sensor_mod

    real_time = sensor_mod.time.time
    monkeypatch.setattr(sensor_mod.time, "time", lambda: real_time() - 3600.0)
    # Sleep past the monotonic interval so debounce should allow another scan.
    await asyncio.sleep(0.03)
    await scanner.scan_once()
    assert calls == 2, "debounce must use monotonic clock, not wall-clock"


# --- CONTENT_CHANGED: capture-pane content-hash diff ---
#
# RegexScanner already captures the pane every 100 ms. Hashing it lets
# us emit a CONTENT_CHANGED event whenever the visible content changes,
# even when no curated pattern matched. This is a fallback edge signal
# alongside the pipe-pane ACTIVITY trigger; together they ensure the
# bucket sees movement regardless of which detection path catches it
# first.


async def test_content_changed_emits_when_pane_text_changes():
    """First capture sets the baseline; second capture with different
    text emits CONTENT_CHANGED with `chars_delta` reflecting the diff
    size. This is the channel the user originally described as
    'every change can be diffed so there's a hard number of how many
    chars have changed.'"""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    captures = ["initial state of pane", "completely different content here"]
    idx = 0

    async def fake_capture() -> str:
        nonlocal idx
        out = captures[idx]
        idx += 1
        return out

    events: list = []
    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append, min_interval_s=0.0
    )
    await scanner.scan_once()  # baseline; no event
    await scanner.scan_once()  # diff; CONTENT_CHANGED

    content_events = [e for e in events if e.kind is Kind.CONTENT_CHANGED]
    assert len(content_events) == 1
    payload = content_events[0].payload
    assert "chars_delta" in payload
    # The size delta should reflect the absolute character difference
    # between "initial state of pane" (21 chars) and "completely
    # different content here" (34 chars).
    assert payload["chars_delta"] == abs(len(captures[1]) - len(captures[0]))


async def test_content_changed_does_not_emit_when_pane_text_unchanged():
    """If the pane text hash matches the previous scan, no CONTENT_CHANGED.
    Otherwise a quiet pane with sticky output would fire one synthetic
    drip per scan_once (10 Hz), drowning the bucket in noise."""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    async def fake_capture() -> str:
        return "stable pane content"

    events: list = []
    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append, min_interval_s=0.0
    )
    for _ in range(5):
        await scanner.scan_once()

    content_events = [e for e in events if e.kind is Kind.CONTENT_CHANGED]
    assert content_events == [], (
        f"expected zero CONTENT_CHANGED on unchanged pane; got {len(content_events)}"
    )


async def test_content_changed_does_not_double_count_with_pattern_match():
    """When a pattern matches, the trajectory already carries the
    relevant signal — emitting CONTENT_CHANGED on the same scan would
    duplicate. The bucket would still tip eventually, but the trace
    would carry redundant drips. Skip CONTENT_CHANGED on scans that
    also produced a PATTERN_MATCH."""
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    captures = ["clean pane", "Please enter sudo Password: "]
    idx = 0

    async def fake_capture() -> str:
        nonlocal idx
        out = captures[idx]
        idx += 1
        return out

    events: list = []
    scanner = RegexScanner(
        DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append, min_interval_s=0.0
    )
    await scanner.scan_once()  # baseline, "clean pane", no events
    await scanner.scan_once()  # password pattern hits

    pattern = [e for e in events if e.kind is Kind.PATTERN_MATCH]
    content = [e for e in events if e.kind is Kind.CONTENT_CHANGED]
    assert len(pattern) == 1
    assert content == [], (
        f"PATTERN_MATCH already covers the change; CONTENT_CHANGED is redundant. "
        f"got {len(content)} content events alongside {len(pattern)} pattern events"
    )
