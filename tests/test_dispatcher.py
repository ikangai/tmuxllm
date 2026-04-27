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

    async def send_text(self, text: str) -> None:
        self.calls.append(("text", text))

    async def send_key(self, key: str) -> None:
        self.calls.append(("key", key))

    async def send_line(self, text: str) -> None:
        self.calls.append(("line", text))

    async def send_signal(self, sig: str) -> None:
        self.calls.append(("sig", sig))


async def test_dispatcher_accepts_when_epoch_fresh():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_text", {"text": "ls"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.EXECUTED
    assert stub.calls == [("text", "ls")]


async def test_dispatcher_rejects_stale_epoch():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_text", {"text": "ls"}),
        reasoning_epoch=state.epoch - 1,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.STALE
    assert stub.calls == []


async def test_dispatcher_routes_send_key():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_key", {"key": "Enter"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.EXECUTED
    assert stub.calls == [("key", "Enter")]


async def test_dispatcher_rejects_send_key_outside_enum():
    """Defense in depth: a bogus key name (typo, injection) must not reach tmux."""
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_key", {"key": "NotARealKey"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


async def test_dispatcher_legacy_send_keys_is_unknown_tool():
    """Legacy `send_keys` tool name no longer routes — split into send_text/send_key."""
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_keys", {"keys": "ls\r"}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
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


async def test_dispatcher_routes_send_line():
    """send_line dispatches to executor.send_line atomically (text + Enter).

    The dispatcher passes the text through; the executor decides how the
    type+Enter atomicity is realised. Confirms the wiring without
    asserting on the underlying tmux send-keys sequence.
    """
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_line", {"text": "echo hello"}),
        reasoning_epoch=state.epoch,
    )
    rv = await d.submit(decision)
    assert rv is DispatchResult.EXECUTED
    assert stub.calls == [("line", "echo hello")]


async def test_dispatcher_send_line_missing_arg_returns_unknown_tool():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_line", {}),
        reasoning_epoch=state.epoch,
    )
    rv = await d.submit(decision)
    assert rv is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


async def test_dispatcher_send_text_missing_arg_returns_unknown_tool():
    """Malformed tool args (missing `text`) must not crash the loop."""
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_text", {}),
        reasoning_epoch=state.epoch,
    )
    result = await d.submit(decision)
    assert result is DispatchResult.UNKNOWN_TOOL
    assert stub.calls == []


async def test_dispatcher_send_key_missing_arg_returns_unknown_tool():
    state = AgentState()
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(
        tool_call=FakeToolCall("send_key", {}),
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
async def test_tmux_executor_send_text_then_enter_runs_command(tmux_server, pane_id):
    """The composed send_text + send_key(Enter) flow submits a command."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_text("echo dispatched")
    await exe.send_key("Enter")

    async def saw_output():
        text = await t.capture_pane(pane_id)
        return "dispatched" in text

    await _poll_until(saw_output, timeout=2.0)


@pytest.mark.tmux
async def test_tmux_executor_send_line_types_and_submits_atomically(
    tmux_server,
    pane_id,
    tmp_path,
):
    """send_line types text AND presses Enter — one tool call, command runs.

    Equivalent end-state to send_text + send_key(Enter) but emitted as a
    single tool call so smaller models can't emit the type-without-Enter
    half. Verified by writing a sentinel file and checking the file
    landed.
    """
    sentinel = tmp_path / "send_line_sentinel.txt"
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_line(f"echo SENT > {sentinel}")

    async def file_landed():
        return sentinel.exists() and sentinel.read_text().strip() == "SENT"

    await _poll_until(file_landed, timeout=2.0)


@pytest.mark.tmux
async def test_tmux_executor_send_text_is_literal(tmux_server, pane_id):
    """send_text types, it does NOT submit even when a trailing \\r is present —
    the old auto-submit hack is gone. send_key('Enter') is the explicit submit."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_text("echo unrun")

    async def saw_literal():
        text = await t.capture_pane(pane_id)
        return "echo unrun" in text

    await _poll_until(saw_literal, timeout=2.0)
    # Without Enter, echo should NOT have produced its own output line.
    text = await t.capture_pane(pane_id)
    lines = [ln.strip() for ln in text.splitlines()]
    assert "unrun" not in lines, "command should not have executed without Enter"


async def test_tmux_executor_send_text_does_not_split_trailing_cr():
    """Regression guard: executor's send_text must NOT reimplement the old
    trailing-\\r→Enter split. It forwards the text to `tmux send-keys -l` in a
    single call — no second send_enter. (A real CR byte in the text will still
    be interpreted as submit by the terminal itself; that's the terminal's
    layer, not ours, and the LLM is steered away from it by the system prompt.)"""

    class RecordingTmux:
        def __init__(self) -> None:
            self.calls: list[tuple[str, ...]] = []

        async def send_keys(self, pane: str, text: str) -> None:
            self.calls.append(("send_keys", pane, text))

        async def send_enter(self, pane: str) -> None:
            self.calls.append(("send_enter", pane))

        async def send_named_key(self, pane: str, key: str) -> None:
            self.calls.append(("send_named_key", pane, key))

    rec = RecordingTmux()
    exe = TmuxPaneExecutor(tmux=rec, pane="%0", shell_pid=123)  # type: ignore[arg-type]
    await exe.send_text("echo ls\r")
    # Exactly one call to the tmux layer, no Enter injected by the executor.
    assert rec.calls == [("send_keys", "%0", "echo ls\r")]


@pytest.mark.tmux
async def test_tmux_executor_send_key_escape(tmux_server, pane_id):
    """Named keys beyond Enter must route. Escape is the minimum TUI test —
    it's byte 0x1b and a pre-split send_keys hack couldn't produce it."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    # No way to easily observe Escape in a bare shell, so the assertion is just
    # "didn't raise" — the send_text/send_key protocol covers routing itself.
    await exe.send_key("Escape")


@pytest.mark.tmux
async def test_tmux_executor_send_text_empty_is_noop(tmux_server, pane_id):
    """Empty string must not crash tmux (tmux rejects send-keys -l "")."""
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_text("")  # must not raise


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
    await exe.send_text("sleep 30")
    await exe.send_key("Enter")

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
