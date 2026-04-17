from tmuxllm.reasoner import Reasoner
from tmuxllm.state import AgentState
from tmuxllm.testing import FakeLLM, FakeToolCall


async def stub_payload() -> dict:
    return {"goal": "x"}


async def test_reasoner_calls_llm_and_records_tool_call():
    llm = FakeLLM(responses=[FakeToolCall(name="send_keys", args={"keys": "ls\r"})])
    state = AgentState()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="you are")
    decision = await r.reason_once()
    assert decision.tool_call.name == "send_keys"
    assert decision.tool_call.args == {"keys": "ls\r"}
    assert decision.reasoning_epoch == state.epoch


async def test_reasoner_records_epoch_at_start_not_after_llm_call():
    """reasoning_epoch must be captured BEFORE the LLM call so later CAS (M11)
    can detect whether events landed during reasoning."""
    from tmuxllm.events import Event, Kind, Tier

    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    epoch_before = state.epoch

    async def payload_that_bumps_epoch() -> dict:
        # Simulate a HIGH event firing during reasoning.
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))
        return {"goal": "x"}

    llm = FakeLLM(responses=[FakeToolCall(name="observe", args={})])
    r = Reasoner(llm=llm, state=state, build_payload=payload_that_bumps_epoch, system_prompt="")
    decision = await r.reason_once()
    assert decision.reasoning_epoch == epoch_before
    assert state.epoch > epoch_before  # epoch DID bump during reasoning


async def test_reasoner_falls_back_to_observe_when_llm_yields_no_tool():
    """If the stream yields only text, the Reasoner returns an 'observe' decision."""

    class TextOnlyLLM:
        async def stream(self, *, messages, tools):
            yield {"type": "text_delta", "text": "hmm"}

    state = AgentState()
    r = Reasoner(llm=TextOnlyLLM(), state=state, build_payload=stub_payload, system_prompt="")
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"


async def test_reasoner_forwards_system_prompt_and_payload_to_llm():
    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["messages"] = messages
            captured["tools"] = tools
            yield {"type": "tool_use", "name": "wait", "input": {}}

    async def payload() -> dict:
        return {"goal": "run tests", "visible": "$"}

    state = AgentState()
    r = Reasoner(llm=CapturingLLM(), state=state, build_payload=payload, system_prompt="you are X")
    await r.reason_once()
    # System prompt is the first message.
    assert captured["messages"][0]["role"] == "system"
    assert captured["messages"][0]["content"] == "you are X"
    # Payload is serialised into the second message.
    assert captured["messages"][1]["role"] == "user"
    assert "run tests" in captured["messages"][1]["content"]
    # Tools list is the full TOOL_SCHEMAS.
    from tmuxllm.tools import TOOL_SCHEMAS

    assert captured["tools"] == TOOL_SCHEMAS


async def test_reasoner_uses_last_tool_use_when_multiple_yielded():
    """If the stream somehow yields multiple tool_use chunks, take the last."""

    class DoubleLLM:
        async def stream(self, *, messages, tools):
            yield {"type": "tool_use", "name": "observe", "input": {}}
            yield {
                "type": "tool_use",
                "name": "done",
                "input": {"summary": "s", "exit_status": "success"},
            }

    state = AgentState()
    r = Reasoner(llm=DoubleLLM(), state=state, build_payload=stub_payload, system_prompt="")
    decision = await r.reason_once()
    assert decision.tool_call.name == "done"


async def test_reasoner_serialises_payload_as_json():
    """Payload must be sent as JSON, not Python repr()."""
    import json

    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["user_content"] = messages[1]["content"]
            yield {"type": "tool_use", "name": "observe", "input": {}}

    async def payload() -> dict:
        return {"goal": "x", "opts": None, "on": True}

    state = AgentState()
    r = Reasoner(
        llm=CapturingLLM(), state=state, build_payload=payload, system_prompt=""
    )
    await r.reason_once()
    # JSON round-trip succeeds with real JSON; repr() would fail (None vs null).
    parsed = json.loads(captured["user_content"])
    assert parsed == {"goal": "x", "opts": None, "on": True}


def test_reasoner_requires_llm_stream():
    """Reasoner must reject non-LLMStream-conforming llm at construction."""
    import pytest

    state = AgentState()

    class NotAnLLM:
        pass

    with pytest.raises((TypeError, AssertionError)):
        Reasoner(
            llm=NotAnLLM(),  # type: ignore[arg-type]
            state=state,
            build_payload=stub_payload,
            system_prompt="",
        )


async def test_reasoner_rejects_unknown_tool_name():
    """If LLM hallucinates a tool name not in TOOL_SCHEMAS, fall back to observe."""

    class HallucinatingLLM:
        async def stream(self, *, messages, tools):
            yield {"type": "tool_use", "name": "launch_missiles", "input": {"target": "moon"}}

    state = AgentState()
    r = Reasoner(
        llm=HallucinatingLLM(), state=state, build_payload=stub_payload, system_prompt=""
    )
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"
    assert "launch_missiles" in decision.tool_call.args.get("note", "")
