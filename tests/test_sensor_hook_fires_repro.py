"""Probe: does tmux's alert-activity hook fire repeatedly, or only once
per activity-flag transition?

Hypothesis: in a detached session (no attached client), tmux sets the
window's activity flag on first output, the alert-activity hook fires
once, and subsequent output does NOT re-fire because the flag is sticky
until viewed. If true, the Sensor's HookListener never sees a second
ACTIVITY event for the same window in a single agent run.
"""

from __future__ import annotations

import asyncio

import pytest

from tmuxllm.installer import install_pane_hooks
from tmuxllm.tmux import TmuxClient


@pytest.fixture
def listener_socket(short_tmp):
    """Bind a Unix socket and accept a single line at a time. Return
    (socket_path, received_list, server_task_handle). Caller awaits the
    handle to clean up. Receives are asynchronous, list grows in place."""
    sock_path = short_tmp / "agent.sock"
    received: list = []

    async def _accept(reader, writer):
        try:
            async for line in reader:
                received.append(line.decode().strip())
        finally:
            writer.close()
            await writer.wait_closed()

    return str(sock_path), received, _accept


async def test_alert_activity_fires_repeatedly_on_each_command(
    tmux_server, pane_id, listener_socket
):
    """Send N short commands to the pane; count how many activity hooks fire.
    If tmux fires once and stops, count==1 confirms the sticky-flag bug."""
    sock_path, received, accept = listener_socket
    server = await asyncio.start_unix_server(accept, path=sock_path)

    try:
        t = TmuxClient(socket=tmux_server)
        await install_pane_hooks(t, pane_id, socket_path=sock_path)
        # Settle: install_pane_hooks runs _normalise_pane_shell, which
        # sends a few keystrokes. The very first output transition arms
        # the alert; we want to start counting AFTER that's flushed.
        await asyncio.sleep(1.5)
        baseline_n = len(received)

        # Now run 5 short commands, each producing distinct output, with
        # 0.5s spacing — well beyond tmux's perception of a single burst.
        for i in range(5):
            await t.send_keys(pane_id, f"echo PROBE_{i}")
            await t.send_named_key(pane_id, "Enter")
            await asyncio.sleep(0.6)

        # Account for any in-flight asynchronous delivery.
        await asyncio.sleep(0.5)

        new_events = received[baseline_n:]
        print(f"\nbaseline events at hook-install settle: {baseline_n}")
        print(f"new events after 5 echo commands:        {len(new_events)}")
        for ev in new_events:
            print(f"  {ev!r}")

        # Each PROBE_i should produce at minimum one activity event.
        # If the hypothesis is correct, we'll see at most 1 (or 0 if the
        # baseline already consumed it).
        activity_count = sum(1 for ev in new_events if ev.startswith("activity"))
        print(f"activity events: {activity_count} / 5 expected")
    finally:
        server.close()
        await server.wait_closed()


async def test_attaching_client_resets_activity_flag(tmux_server, pane_id, listener_socket):
    """Variant: between commands, run `tmux refresh-client` or similar
    to clear the activity flag. If activity hook then fires per command,
    that confirms the sticky-flag mechanism."""
    sock_path, received, accept = listener_socket
    server = await asyncio.start_unix_server(accept, path=sock_path)

    try:
        t = TmuxClient(socket=tmux_server)
        await install_pane_hooks(t, pane_id, socket_path=sock_path)
        await asyncio.sleep(1.5)
        baseline_n = len(received)

        for i in range(5):
            await t.send_keys(pane_id, f"echo PROBE_{i}")
            await t.send_named_key(pane_id, "Enter")
            await asyncio.sleep(0.4)
            # Force-clear the activity flag by selecting the window
            # (mimics a client looking at it).
            await asyncio.create_subprocess_exec(
                "tmux",
                "-L",
                tmux_server,
                "select-window",
                "-t",
                "t",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.sleep(0.2)

        await asyncio.sleep(0.5)

        new_events = received[baseline_n:]
        print("\nWith select-window between commands:")
        print(f"  events: {len(new_events)}")
        for ev in new_events:
            print(f"  {ev!r}")
        activity_count = sum(1 for ev in new_events if ev.startswith("activity"))
        print(f"  activity events: {activity_count} / 5 expected")
    finally:
        server.close()
        await server.wait_closed()
