import asyncio
import socket

from tmuxllm.events import Kind
from tmuxllm.sensor import HookListener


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
