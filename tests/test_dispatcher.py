from tmuxllm.dispatcher import Dispatcher, DispatchResult
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.reasoner import Decision
from tmuxllm.state import AgentState
from tmuxllm.testing import FakeToolCall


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
