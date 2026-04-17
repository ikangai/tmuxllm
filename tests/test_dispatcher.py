import asyncio

import pytest

from tmuxllm.dispatcher import Dispatcher, DispatchResult, TmuxPaneExecutor
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.reasoner import Decision
from tmuxllm.state import AgentState
from tmuxllm.testing import FakeToolCall
from tmuxllm.tmux import TmuxClient


class StubExec:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def send_keys(self, keys: str) -> None:
        self.calls.append(("keys", keys))

    async def send_signal(self, sig: str) -> None:
        self.calls.append(("sig", sig))


async def test_dispatcher_accepts_when_epoch_fresh():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_keys", {"keys": "ls\r"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.EXECUTED
    assert stub.calls == [("keys", "ls\r")]


async def test_dispatcher_rejects_stale_epoch():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_keys", {"keys": "ls\r"}),
        reasoning_epoch=state.epoch - 1,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.STALE
    assert stub.calls == []


async def test_dispatcher_routes_send_signal():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_signal", {"signal": "SIGINT"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.EXECUTED
    assert stub.calls == [("sig", "SIGINT")]


async def test_dispatcher_wait_and_observe_are_noops():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    for name in ("wait", "observe"):
        decision = Decision(
            tool_call=FakeToolCall(name, {}),
            reasoning_epoch=state.epoch,
        )
        result = await d.submit(decision)
        assert result is DispatchResult.EXECUTED
    assert stub.calls == []


async def test_dispatcher_done_returns_done():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("done", {"summary": "ok", "exit_status": "success"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.DONE
    assert stub.calls == []


async def test_dispatcher_unknown_tool_returns_unknown_tool():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("mystery_tool", {}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


async def test_dispatcher_stale_done_returns_stale_not_done():
    """Stale-epoch check must fire BEFORE tool routing — even for `done`, so a
    done-decision built on old state gets re-reasoned instead of terminating."""
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("done", {"summary": "ok", "exit_status": "success"}),
        reasoning_epoch=state.epoch - 1,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.STALE


async def test_dispatcher_send_keys_missing_arg_returns_unknown_tool():
    """Malformed tool args (missing `keys`) must not crash the loop."""
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_keys", {}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


async def test_dispatcher_send_signal_missing_arg_returns_unknown_tool():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_signal", {}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


def test_dispatcher_requires_pane_executor():
    """Non-PaneExecutor-conforming executor must be rejected at construction."""
    state = AgentState()

    class NotAnExecutor:
        pass

    with pytest.raises(TypeError, match="PaneExecutor"):
        Dispatcher(state=state, executor=NotAnExecutor())  # type: ignore[arg-type]


# --- TmuxPaneExecutor (real tmux) ---


async def _poll_until(predicate, *, timeout: float = 2.0, interval: float = 0.02):  # noqa: ASYNC109
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last = None
    while loop.time() < deadline:
        last = await predicate()
        if last:
            return last
        await asyncio.sleep(interval)
    raise AssertionError(f"predicate never became truthy within {timeout}s; last={last!r}")


@pytest.mark.tmux
async def test_tmux_executor_send_keys_with_enter_runs_command(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_keys("echo dispatched\r")

    async def saw_output():
        text = await t.capture_pane(pane_id)
        return "dispatched" in text

    await _poll_until(saw_output, timeout=2.0)


@pytest.mark.tmux
async def test_tmux_executor_send_keys_without_enter_is_literal(tmux_server, pane_id):
    """No trailing \\r → text is typed but not executed."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_keys("echo unrun")

    async def saw_literal():
        text = await t.capture_pane(pane_id)
        return "echo unrun" in text

    await _poll_until(saw_literal, timeout=2.0)
    # And "unrun" standalone (the echo output) should NOT appear.
    text = await t.capture_pane(pane_id)
    # The literal "echo unrun" is in the buffer once; echo's stdout would put
    # "unrun" on its own next line. Detect that by looking for a line that is
    # exactly "unrun" (no "echo " prefix on it).
    lines = [ln.strip() for ln in text.splitlines()]
    assert "unrun" not in lines, "command should not have executed without Enter"


@pytest.mark.tmux
async def test_tmux_executor_send_signal_ignores_unknown_signal_name(tmux_server, pane_id):
    """A bogus signal name must no-op, not raise AttributeError or TypeError
    (e.g. `sig="signal"` would resolve to the signal module's `signal` function)."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_signal("NOT_A_SIGNAL")  # must not raise
    await exe.send_signal("signal")  # resolves to a function, not an int


@pytest.mark.tmux
async def test_tmux_executor_send_signal_tolerates_proc_exit(tmux_server, pane_id, monkeypatch):
    """If the foreground process exits between the tpgid read and the killpg
    call, ESRCH must be swallowed silently rather than propagating."""
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=shell_pid)

    # Force _read_tpgid to return a non-shell pgid so we reach os.killpg.
    async def fake_tpgid(self, tty):
        return shell_pid + 1

    monkeypatch.setattr(TmuxPaneExecutor, "_read_tpgid", fake_tpgid)

    def boom(pgid, signum):
        raise ProcessLookupError("race: process already exited")

    monkeypatch.setattr("tmuxllm.dispatcher.os.killpg", boom)

    await exe.send_signal("SIGINT")  # must not raise


@pytest.mark.tmux
async def test_tmux_executor_send_signal_is_noop_when_shell_idle(tmux_server, pane_id):
    """Foreground pgid == shell_pid → nothing to signal, must not raise."""
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=shell_pid)
    # Shell is idle right after session creation; pgid equals shell_pid.
    await exe.send_signal("SIGINT")  # should return cleanly


@pytest.mark.tmux
async def test_tmux_executor_send_signal_interrupts_foreground(tmux_server, pane_id):
    """SIGINT to a running `sleep` should return the shell to idle."""
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=shell_pid)

    # Start a long-running foreground process.
    await exe.send_keys("sleep 30\r")

    async def sleep_is_foreground():
        cmd = await t.current_command(pane_id)
        return cmd == "sleep"

    await _poll_until(sleep_is_foreground, timeout=2.0)

    await exe.send_signal("SIGINT")

    async def shell_is_foreground_again():
        cmd = await t.current_command(pane_id)
        # pane_current_command returns the shell's command name when idle
        # (zsh/bash/sh etc). Anything other than "sleep" means we interrupted.
        return cmd != "sleep"

    await _poll_until(shell_is_foreground_again, timeout=3.0)
