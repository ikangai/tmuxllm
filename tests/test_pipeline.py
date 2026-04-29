import asyncio

import pytest

from tmuxllm.installer import install_pane_hooks
from tmuxllm.pipeline import PipelineRunner
from tmuxllm.state import AgentState, ShishiOdoshiBucket
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_pipeline_observes_real_cmd(short_tmp, tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    # Small bucket so a single sleep-1 command's events (CMD_CHANGE,
    # TOOL_STARTED, PROMPT_READY) tip on accumulation. Default capacity
    # (10) needs ~2 commands' worth of events; this test runs only one.
    state = AgentState(bucket=ShishiOdoshiBucket(capacity=2.0, leak_rate=0.0, max_wait_s=1e9))
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))

    task = asyncio.create_task(runner.run())
    await runner.ready.wait()

    # Drive the pane with a long-enough command for Poller's 100ms tick to
    # see both CMD_CHANGE (zsh → sleep) and TOOL_STARTED (tpgid changed).
    await t.send_keys(pane_id, "sleep 1")
    await t.send_enter(pane_id)

    # Poll for the bucket to tip (epoch > 0).
    deadline = asyncio.get_running_loop().time() + 3.0
    while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        if state.epoch > 0:
            break
        await asyncio.sleep(0.05)

    runner.stop()
    await asyncio.wait_for(task, timeout=3.0)

    assert state.epoch > 0
    kinds = {ev.kind for ev in state.recent_events()}
    assert kinds  # at least one event landed


async def test_pipeline_stop_is_clean(short_tmp, tmux_server, pane_id):
    """Starting then stopping immediately must not hang."""
    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = AgentState()
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))
    task = asyncio.create_task(runner.run())
    await runner.ready.wait()
    runner.stop()
    await asyncio.wait_for(task, timeout=2.0)


async def test_scan_loop_suppresses_tmux_error_after_pane_death(short_tmp, tmux_server, pane_id):
    """Once the pane dies, capture-pane in the scan loop raises TmuxError.
    That must NOT propagate and tear down the TaskGroup — otherwise a PANE_DEAD
    event from the Poller never reaches the reasoner in a clean state.
    """
    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = AgentState()
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))
    task = asyncio.create_task(runner.run())
    await runner.ready.wait()

    # Kill the pane (and its session).
    kill = await asyncio.create_subprocess_exec(
        "tmux",
        "-L",
        tmux_server,
        "kill-pane",
        "-t",
        pane_id,
    )
    await kill.wait()

    # Give the scan loop several iterations to observe the dead pane. The
    # runner should stay alive (waiting for stop()) rather than crash.
    await asyncio.sleep(0.3)
    assert not task.done() or task.exception() is None, (
        f"scan loop should survive pane death; task exc={task.exception()}"
    )

    runner.stop()
    await asyncio.wait_for(task, timeout=2.0)


async def test_scan_loop_drives_state_tick(short_tmp, tmux_server, pane_id):
    """The 100ms scan loop must call state.tick() so the bucket's max-wait
    watchdog can fire without depending on new drips."""

    class SpyState(AgentState):
        tick_calls: int = 0

        def tick(self, now_mono: float | None = None) -> bool:
            self.tick_calls += 1
            return super().tick(now_mono)

    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = SpyState()
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))
    task = asyncio.create_task(runner.run())
    await runner.ready.wait()
    # Scan loop tick is 100ms — 350ms should yield ~3 calls.
    await asyncio.sleep(0.35)
    runner.stop()
    await asyncio.wait_for(task, timeout=2.0)

    assert state.tick_calls >= 2


async def test_pipeline_emits_heartbeat_after_idle(short_tmp, tmux_server, pane_id):
    """Heartbeat watchdog: a totally idle pane (no output, no commands)
    must still produce a HEARTBEAT drip every `heartbeat_s` so the bucket
    can never go indefinitely silent. Closes the bug class found in the
    wake-gate Task 4 stall: any single missed event leaves the reasoner
    blocked forever otherwise.
    """
    from tmuxllm.events import Kind

    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = AgentState()
    # Tight heartbeat for the test — production default is 60s.
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path), heartbeat_s=0.3)
    task = asyncio.create_task(runner.run())
    await runner.ready.wait()

    # Poll for heartbeats to land. Don't drive any pane work — the only
    # path producing HEARTBEAT events should be the scan_loop watchdog.
    deadline = asyncio.get_running_loop().time() + 2.0
    while asyncio.get_running_loop().time() < deadline:  # noqa: ASYNC110
        heartbeats = [ev for ev in state.recent_events() if ev.kind is Kind.HEARTBEAT]
        if len(heartbeats) >= 2:
            break
        await asyncio.sleep(0.05)

    runner.stop()
    await asyncio.wait_for(task, timeout=2.0)

    heartbeats = [ev for ev in state.recent_events() if ev.kind is Kind.HEARTBEAT]
    assert len(heartbeats) >= 2, (
        f"expected ≥2 heartbeats with heartbeat_s=0.3 over ~2s; got {len(heartbeats)}"
    )


async def test_pipeline_default_heartbeat_does_not_fire_quickly(short_tmp, tmux_server, pane_id):
    """Production default is generous (60s), so a short test window
    must not see a heartbeat. This pins the default at "occasional",
    not "noisy" — the heartbeat is a defensive backstop, not a primary
    drip source."""
    from tmuxllm.events import Kind

    t = TmuxClient(socket=tmux_server)
    sock_path = short_tmp / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = AgentState()
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))
    task = asyncio.create_task(runner.run())
    await runner.ready.wait()
    await asyncio.sleep(0.35)
    runner.stop()
    await asyncio.wait_for(task, timeout=2.0)

    heartbeats = [ev for ev in state.recent_events() if ev.kind is Kind.HEARTBEAT]
    assert heartbeats == [], (
        f"default heartbeat must be ≫ 0.35s (production: 60s); got {len(heartbeats)}"
    )
