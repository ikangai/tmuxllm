"""Regression: wake-gate Task 4 stall — multi-line heredoc dispatch
followed by Sensor going silent.

The benchmark agent stalled at 4:00 mid-task after dispatching a 30-line
heredoc via send_keys. The pane subsequently ran `python3 …`, the script
errored, the prompt returned — but the Sensor emitted ZERO events for
that work. With the wake-gate's `wait_for_release`, no events = no tip
= reasoner blocks indefinitely.

Pre-fix:
  - alert-activity hooks installed via `set-hook -t <pane>` silently
    failed to register (verified: only `set-hook -g` actually persists).
  - Even when registered globally, alert-activity only fires on
    non-current windows of attached clients — useless for the agent's
    single-pane detached layout.
  - The 100ms Poller was the sole event source. Sub-100ms processes
    fall between polls and emit no events.

Post-fix:
  - `pipe-pane` routes every byte through the bundled
    `pane-output-trigger`, which emits debounced `activity <pane>`
    events to the agent socket regardless of attached / current-window
    state. (Replaces the dead alert-* path in `installer.py`.)
  - `RegexScanner` hashes pane content and emits `CONTENT_CHANGED` when
    visible text changes between scans without a curated pattern hit
    — covers the residual cases pipe-pane misses.
  - `PipelineRunner.scan_loop` emits `HEARTBEAT` every `heartbeat_s`
    so a totally idle pane still drips into the bucket.

This test asserts ≥1 event reaches `state.on_push` after a heredoc +
`python3` dispatch. Pre-fix it was 0; post-fix the bucket sees the
real edge signals.

See `docs/plans/2026-04-29-sensor-stall-investigation.md`.
"""

from __future__ import annotations

import asyncio

import pytest

from tmuxllm.events import Event
from tmuxllm.installer import install_pane_hooks
from tmuxllm.pipeline import PipelineRunner
from tmuxllm.state import AgentState, ShishiOdoshiBucket
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_heredoc_then_command_emits_events(tmux_server, pane_id, short_tmp):
    """Drive a real tmux pane: send a 30-line heredoc, then run a tiny
    Python script that completes in <100ms. Pre-fix this produced zero
    events (the Sensor's only source was a 100ms Poller that missed both
    transitions). Post-fix it produces several `activity` and
    `content_changed` events as the bytes flow through pipe-pane and
    the capture-pane diff."""
    socket_path = str(short_tmp / "agent.sock")
    t = TmuxClient(socket=tmux_server)

    state = AgentState(bucket=ShishiOdoshiBucket(capacity=1e9, leak_rate=0.0, max_wait_s=1e9))
    observed: list[Event] = []
    state.on_push = observed.append

    pipeline = PipelineRunner(tmux=t, pane=pane_id, state=state, socket_path=socket_path)
    pipeline_task = asyncio.create_task(pipeline.run())

    # Wait for the pipeline to be ready (listener bound), then install
    # the same monitor-activity / monitor-silence / monitor-bell hooks
    # the real agent uses. Without these the only event source is the
    # 100ms Poller, which can miss <100ms commands.
    try:
        await asyncio.wait_for(pipeline.ready.wait(), timeout=5.0)
        await install_pane_hooks(t, pane_id, socket_path=socket_path)
        # Let the install settle (it sends commands into the pane).
        await asyncio.sleep(0.5)

        # Build a 30-line heredoc body — same shape the benchmark agent
        # used (write a script then immediately run it).
        body_lines = [f"# line {i}" for i in range(28)]
        heredoc = (
            "cat << 'EOF' > /tmp/hd_repro.py\n"
            "import sys; print('hd-output'); sys.exit(0)\n"
            + "\n".join(body_lines)
            + "\nEOF\npython3 /tmp/hd_repro.py"
        )

        # Snapshot pre-dispatch event count so we can split the timeline.
        baseline_n = len(observed)

        # Dispatch. send_keys-with-newlines goes through the line-by-line
        # path in tmux.py:222 (split + Enter between lines).
        await t.send_keys(pane_id, heredoc)
        await t.send_named_key(pane_id, "Enter")

        # Poll up to 3 seconds for events to arrive. With pipe-pane
        # debouncing at 100ms and capture-pane diffing at 100ms, several
        # events should land within the first second.
        deadline = asyncio.get_running_loop().time() + 3.0
        while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
            if len(observed) - baseline_n >= 1:
                break
            await asyncio.sleep(0.05)

        post_dispatch = observed[baseline_n:]
        # Without the Sensor fix, this assertion was the bug:
        # post_dispatch == [] for at least 6 seconds. Now ≥1 event lands
        # well within the deadline.
        assert len(post_dispatch) >= 1, (
            "no events captured for heredoc + python3 dispatch; "
            f"sensor stall not fixed. observed={observed!r}"
        )
    finally:
        pipeline.stop()
        # Pipeline.run blocks on _stop.wait() — if its TaskGroup raised,
        # this awaits to surface the exception cleanly.
        try:
            await asyncio.wait_for(pipeline_task, timeout=2.0)
        except (TimeoutError, Exception) as exc:
            print(f"pipeline_task end state: {type(exc).__name__}: {exc}")
