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


async def test_regex_pass_non_priority_events_have_priority_false():
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.sensor import RegexScanner

    events: list = []

    async def fake_capture() -> str:
        return "error: boom"

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    err_event = next(e for e in events if e.payload.get("name") == "error")
    assert err_event.payload.get("priority") is False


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
