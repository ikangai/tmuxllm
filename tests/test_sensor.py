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
