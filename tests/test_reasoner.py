from tmuxllm.reasoner import Reasoner
from tmuxllm.state import AgentState, ShishiOdoshiBucket
from tmuxllm.testing import FakeLLM, FakeToolCall


def _make_state(**kw) -> AgentState:
    """AgentState with instant-tip bucket (capacity=0.5, leak=0) for tests
    focused on Reasoner behavior.

    Pre-revision the bucket bypassed for HIGH-tier events; these tests
    depend on a single state.push tipping the bucket so the reasoner's
    settling gate fires. Under the new bucket-as-content-carrier design
    (`docs/plans/2026-04-28-bucket-as-content-carrier.md`), a single push
    no longer tips the default capacity-10 bucket. This helper restores
    the old "immediate tip" semantics for the bucket-agnostic tests.
    """
    return AgentState(bucket=ShishiOdoshiBucket(capacity=0.5, leak_rate=0.0), **kw)


async def stub_payload() -> dict:
    return {"goal": "x"}


async def test_reasoner_calls_llm_and_records_tool_call():
    llm = FakeLLM(responses=[FakeToolCall(name="send_text", args={"text": "ls"})])
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="you are")
    decision = await r.reason_once()
    assert decision.tool_call.name == "send_text"
    assert decision.tool_call.args == {"text": "ls"}
    assert decision.reasoning_epoch == state.epoch


async def test_reasoner_records_epoch_at_start_not_after_llm_call():
    """reasoning_epoch must be captured BEFORE the LLM call so later CAS (M11)
    can detect whether events landed during reasoning."""
    from tmuxllm.events import Event, Kind, Tier

    state = _make_state()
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

    state = _make_state()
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

    state = _make_state()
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

    state = _make_state()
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

    state = _make_state()
    r = Reasoner(llm=CapturingLLM(), state=state, build_payload=payload, system_prompt="")
    await r.reason_once()
    # JSON round-trip succeeds with real JSON; repr() would fail (None vs null).
    parsed = json.loads(captured["user_content"])
    assert parsed == {"goal": "x", "opts": None, "on": True}


def test_reasoner_requires_llm_stream():
    """Reasoner must reject non-LLMStream-conforming llm at construction."""
    import pytest

    state = _make_state()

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

    state = _make_state()
    r = Reasoner(llm=HallucinatingLLM(), state=state, build_payload=stub_payload, system_prompt="")
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"
    assert "launch_missiles" in decision.tool_call.args.get("note", "")


# --- reason_loop / cancellation tests ---


import asyncio  # noqa: E402

from tmuxllm.events import Event, Kind, Tier  # noqa: E402


async def test_reason_loop_respects_observe_tool_and_continues():
    """observe → loop should NOT terminate; next decision should be fetched."""
    llm = FakeLLM(
        responses=[
            FakeToolCall(name="observe", args={}),
            FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"}),
        ]
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decisions: list = []

    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    async def trigger_next():
        # Wait past first settling + first decision, then push a new HIGH event
        # to unblock the second settling cycle.
        await asyncio.sleep(0.05)
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "x"}))

    async def collect(d):
        decisions.append(d)

    async with asyncio.TaskGroup() as tg:
        tg.create_task(trigger_next())
        tg.create_task(r.reason_loop(on_decision=collect, terminate_on_done=True))

    assert [d.tool_call.name for d in decisions] == ["observe", "done"]


async def test_wait_decision_blocks_loop_until_high_event():
    """When the model returns `wait`, the reason_loop must suspend until a
    HIGH event lands (not just re-reason after the next settling window).

    Without this, `wait` is a no-op and the model gets re-prompted every
    settling_window_s seconds, leading to impatient SIGINTs on long-running
    silent commands.
    """
    llm = FakeLLM(
        responses=[
            FakeToolCall(name="wait", args={}),
            FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"}),
        ]
    )
    state = _make_state()
    # Prime first settling so the first decision can be reached quickly.
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decisions: list = []

    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    def collect(d):
        decisions.append(d.tool_call.name)

    loop_task = asyncio.create_task(r.reason_loop(on_decision=collect, terminate_on_done=True))

    # Wait until the first `wait` decision lands.
    for _ in range(100):
        await asyncio.sleep(0.005)
        if decisions:
            break
    assert decisions == ["wait"], f"first decision should be wait: {decisions}"

    # Give the loop ~10× the settling window. Without proper wait semantics,
    # the loop would re-reason and consume the second response (`done`).
    await asyncio.sleep(0.1)
    assert decisions == ["wait"], f"loop re-reasoned after `wait` without an interrupt: {decisions}"

    # Fire a HIGH event — loop should now reason again and consume `done`.
    state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.SILENCE, payload={}))
    await asyncio.wait_for(loop_task, timeout=1.0)
    assert decisions == ["wait", "done"]


async def test_reason_loop_cancels_in_flight_on_interrupt():
    """A new HIGH event mid-reasoning must abort the LLM call (was_cancelled=True)."""
    llm = FakeLLM(
        responses=[
            FakeToolCall(name="observe", args={}),
            FakeToolCall(name="done", args={"summary": "", "exit_status": "success"}),
        ],
        delay_s=1.0,  # long, so the interrupt arrives during streaming
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    async def interrupt_mid_call():
        # Wait past settling gate (~0.01s) plus some ramp-up into the stream's delay.
        await asyncio.sleep(0.1)
        state.push(Event(ts=2, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))

    async with asyncio.TaskGroup() as tg:
        tg.create_task(interrupt_mid_call())
        tg.create_task(r.reason_loop(on_decision=lambda _d: None, terminate_on_done=True))

    # The first in-flight call was aborted.
    assert llm.was_cancelled


async def test_reason_loop_terminates_on_done():
    """done → loop should exit cleanly."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"})]
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decisions: list = []

    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    await asyncio.wait_for(
        r.reason_loop(on_decision=decisions.append, terminate_on_done=True),
        timeout=1.0,
    )
    assert [d.tool_call.name for d in decisions] == ["done"]


async def test_reason_once_cancellable_returns_none_on_interrupt():
    """A cancelled in-flight call returns None (so the loop can re-reason)."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="observe", args={})],
        delay_s=1.0,
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    async def bump():
        await asyncio.sleep(0.05)
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))

    bump_task = asyncio.create_task(bump())
    result = await r.reason_once_cancellable()
    await bump_task
    assert result is None
    assert llm.was_cancelled


async def test_reason_loop_priority_bypasses_settling_window():
    """A priority-marked HIGH event (sudo Password:) must reach the LLM before
    the full settling window elapses — `sudo`'s echo window is only a few
    seconds and normal settling + reasoning can miss it."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"})]
    )
    state = _make_state()
    # Push a priority-marked HIGH event (what the sensor emits on Password: match).
    state.push(
        Event(
            ts=0,
            tier=Tier.HIGH,
            kind=Kind.PATTERN_MATCH,
            payload={"name": "password", "priority": True},
        )
    )

    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        # Very long settling window so the bypass/no-bypass cases are clearly
        # separated. If bypass works, FakeLLM (zero delay) finishes in ms;
        # if broken, we'd eat the full 5s window.
        settling_window_s=5.0,
    )

    start = asyncio.get_running_loop().time()
    await asyncio.wait_for(
        r.reason_loop(on_decision=lambda _d: None, terminate_on_done=True),
        timeout=6.0,
    )
    elapsed = asyncio.get_running_loop().time() - start
    # Wide margin: 5× slack below the 5s window rules out CI-load flake.
    assert elapsed < 1.0, (
        f"priority bypass failed: reason_loop took {elapsed:.3f}s "
        f"with settling_window_s=5.0s (should have bypassed)"
    )


async def test_reason_loop_blocks_when_no_release_is_pending():
    """Under the wake-gate design (`wait_for_release`), the reason_loop
    blocks indefinitely when nothing has tipped the bucket — there is no
    settling-window timeout fallback. Replaces the old
    `test_reason_loop_no_priority_waits_full_settling` (which verified
    the settling-window timeout that the new design removes)."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"})]
    )
    # Default-capacity bucket; no events pushed → never tips.
    state = AgentState()

    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
    )

    # Loop should never reach the LLM call — wait_for_release blocks forever.
    try:
        await asyncio.wait_for(
            r.reason_loop(on_decision=lambda _d: None, terminate_on_done=True),
            timeout=0.2,
        )
        raise AssertionError("reason_loop completed; expected to block on wait_for_release")
    except TimeoutError:
        pass


async def test_reason_loop_advances_on_first_tip():
    """The complement: with a small bucket where a single push tips, the
    loop reaches the LLM call quickly. Confirms the gate isn't over-
    blocking after the design change."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"})]
    )
    state = _make_state()  # capacity=0.5 → single push tips
    state.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PROMPT_READY, payload={}))

    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="")
    await asyncio.wait_for(
        r.reason_loop(on_decision=lambda _d: None, terminate_on_done=True),
        timeout=1.0,
    )


# --- Malformed tool-call parser retry (§8 known risk #4) ---


async def test_reasoner_retries_malformed_args_then_succeeds():
    """If the LLM's first tool-use has unparseable args (the `_raw` fallback
    from llm.py's JSON parser), the reasoner must re-call with a retry hint
    and accept the second, well-formed attempt — not propagate the garbage."""
    malformed = FakeToolCall(name="send_text", args={"_raw": '{"text": "ls'})
    valid = FakeToolCall(name="send_text", args={"text": "ls"})
    llm = FakeLLM(responses=[malformed, valid])
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once()
    assert decision.tool_call.name == "send_text"
    assert decision.tool_call.args == {"text": "ls"}
    # FakeLLM was called twice — retry landed.
    assert llm._idx == 2


async def test_reasoner_exhausts_retries_falls_back_to_observe():
    """After max_parser_retries attempts that all fail to parse, the decision
    degrades to `observe` with a diagnostic note — better than feeding garbage
    into the Dispatcher (which would just return UNKNOWN_TOOL) and burning an
    LLM cycle to nothing."""
    malformed = FakeToolCall(name="send_text", args={"_raw": '{"text": "oops'})
    llm = FakeLLM(responses=[malformed, malformed, malformed])
    state = _make_state()
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="sys",
        max_parser_retries=2,  # 3 total attempts
    )
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"
    assert "malformed" in decision.tool_call.args.get("note", "").lower()
    assert llm._idx == 3  # all attempts used


async def test_reasoner_no_retry_when_first_attempt_succeeds():
    """A well-formed first attempt must not trigger a speculative retry —
    retries cost a full LLM round-trip each."""
    valid = FakeToolCall(name="observe", args={})
    llm = FakeLLM(responses=[valid])
    state = _make_state()
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="sys",
        max_parser_retries=3,
    )
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"
    assert llm._idx == 1  # no retries triggered


async def test_reasoner_max_parser_retries_zero_disables_retry():
    """max_parser_retries=0 means one attempt, no retries — the malformed call
    flows through to the degrade-to-observe path immediately."""
    malformed = FakeToolCall(name="send_text", args={"_raw": "oops"})
    llm = FakeLLM(responses=[malformed])
    state = _make_state()
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="sys",
        max_parser_retries=0,
    )
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"
    assert llm._idx == 1


async def test_reasoner_retry_prompt_includes_raw_args():
    """For the LLM to self-correct it has to see what it broke. The retry
    prompt must reference the malformed raw args; otherwise a small local
    model just re-emits the same garbage."""
    malformed = FakeToolCall(name="send_text", args={"_raw": "ZZ_UNIQUE_MARKER"})
    valid = FakeToolCall(name="observe", args={})

    captured: list[list[dict]] = []

    class CapturingLLM:
        def __init__(self) -> None:
            self._idx = 0

        async def stream(self, *, messages, tools):
            captured.append(list(messages))
            if self._idx == 0:
                self._idx += 1
                yield {"type": "tool_use", "name": malformed.name, "input": dict(malformed.args)}
                return
            self._idx += 1
            yield {"type": "tool_use", "name": valid.name, "input": dict(valid.args)}

    state = _make_state()
    r = Reasoner(llm=CapturingLLM(), state=state, build_payload=stub_payload, system_prompt="sys")
    await r.reason_once()
    assert len(captured) == 2, f"expected 2 LLM calls, got {len(captured)}"
    retry_messages = captured[1]
    # Second call's messages must mention the malformed raw args somewhere.
    joined = "".join(str(m.get("content", "")) for m in retry_messages)
    assert "ZZ_UNIQUE_MARKER" in joined, (
        f"retry prompt must surface the malformed args; got: {joined!r}"
    )


async def test_reasoner_cancellable_retries_malformed_args():
    """Retry also applies to the cancellable path so real-world usage (where
    reason_loop calls reason_once_cancellable, not reason_once) benefits too."""
    malformed = FakeToolCall(name="send_text", args={"_raw": '{"text": "ls'})
    valid = FakeToolCall(name="send_text", args={"text": "ls"})
    llm = FakeLLM(responses=[malformed, valid])
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    # Simulate post-settling state (the real reason_loop clears interrupt
    # via wait_for_settling before calling reason_once_cancellable).
    state.interrupt.clear()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once_cancellable()
    assert decision is not None
    assert decision.tool_call.name == "send_text"
    assert decision.tool_call.args == {"text": "ls"}


async def test_reasoner_cancellable_interrupt_during_retry_returns_none():
    """If an interrupt lands between retry attempts, the cancellable path must
    abandon the retry loop and return None (so the outer loop re-reasons with
    fresh observation, not pile more LLM calls on stale state)."""
    # First attempt is malformed (delay_s buys us time to fire interrupt);
    # we never reach the second response because interrupt fires first.
    malformed = FakeToolCall(name="send_text", args={"_raw": "oops"})
    valid = FakeToolCall(name="send_text", args={"text": "ls"})
    llm = FakeLLM(responses=[malformed, valid], delay_s=0.2)
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    state.interrupt.clear()  # post-settling state; see note on the happy-path test above
    reasoning_epoch_before = state.epoch
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")

    async def interrupt_mid_retry():
        # Let attempt-1 start streaming, then fire an interrupt before it
        # finishes the malformed response.
        await asyncio.sleep(0.05)
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))

    async with asyncio.TaskGroup() as tg:
        interrupt_task = tg.create_task(interrupt_mid_retry())
        result_task = tg.create_task(r.reason_once_cancellable())
        await interrupt_task
    result = result_task.result()
    assert result is None
    # State moved forward because interrupt landed during the cycle.
    assert state.epoch > reasoning_epoch_before


# --- PANE_DEAD handling (§8 known risk #5) ---


async def test_reason_loop_synthesizes_done_on_pane_dead_without_llm_call():
    """A dead pane is a terminal state: the reasoner must short-circuit with a
    synthetic `done(exit_status='error')` and never call the LLM. Calling the
    LLM would waste a round-trip on a pane we can't drive anyway."""
    # FakeLLM with ZERO responses — any call will raise "exhausted".
    llm = FakeLLM(responses=[])
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PANE_DEAD, payload={"pane": "%0"}))
    decisions: list = []
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )
    await asyncio.wait_for(
        r.reason_loop(on_decision=decisions.append, terminate_on_done=True),
        timeout=1.0,
    )
    assert len(decisions) == 1
    assert decisions[0].tool_call.name == "done"
    assert decisions[0].tool_call.args.get("exit_status") == "error"
    assert "pane" in decisions[0].tool_call.args.get("summary", "").lower()


async def test_reason_loop_pane_dead_terminates_even_without_terminate_on_done():
    """PANE_DEAD is stronger than a user-driven `done`: even with
    terminate_on_done=False the loop must exit, because we cannot continue
    reasoning about a dead pane."""
    llm = FakeLLM(responses=[])
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PANE_DEAD, payload={}))
    decisions: list = []
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )
    # Even with terminate_on_done=False, PANE_DEAD must force termination.
    await asyncio.wait_for(
        r.reason_loop(on_decision=decisions.append, terminate_on_done=False),
        timeout=1.0,
    )
    assert decisions[0].tool_call.name == "done"


async def test_reason_loop_no_pane_dead_flag_runs_normal_flow():
    """Control: with no PANE_DEAD in state, the reasoner runs the normal
    LLM flow and uses the model's own `done` decision."""
    llm = FakeLLM(
        responses=[FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"})]
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decisions: list = []
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )
    await asyncio.wait_for(
        r.reason_loop(on_decision=decisions.append, terminate_on_done=True),
        timeout=1.0,
    )
    # LLM WAS called — normal flow.
    assert decisions[0].tool_call.args.get("exit_status") == "success"


async def test_reason_loop_pane_dead_termination_survives_log_eviction():
    """Regression: PANE_DEAD termination must not depend on the event staying
    in the log. A burst of >max_events HIGH events after PANE_DEAD would
    otherwise push it out of the ring buffer and leave the reasoner looping
    forever. The sticky `state.pane_dead` flag fixes that."""
    llm = FakeLLM(responses=[])
    state = AgentState(max_events=4)  # tiny log so we can force eviction
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PANE_DEAD, payload={}))
    # Flood past the log bound; PANE_DEAD gets evicted.
    for i in range(10):
        state.push(Event(ts=i + 1, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    assert not any(ev.kind is Kind.PANE_DEAD for ev in state.recent_events()), (
        "precondition: PANE_DEAD should have been evicted"
    )
    assert state.pane_dead, "flag must survive eviction"

    decisions: list = []
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        settling_window_s=0.01,
    )
    await asyncio.wait_for(
        r.reason_loop(on_decision=decisions.append, terminate_on_done=True),
        timeout=1.0,
    )
    assert decisions[0].tool_call.name == "done"


async def test_reason_loop_pane_dead_skips_llm_call():
    """PANE_DEAD must short-circuit to `done(error)` without an LLM call.
    Under the wake-gate design, the pane_dead check sits AFTER the gate
    (was: after settling); the gate returns on the PANE_DEAD-triggered
    release, the check fires, and the LLM is bypassed.

    Verifies the LLM is never called by using FakeLLM(responses=[]) —
    any attempted call raises "FakeLLM exhausted." Renamed from
    `test_reason_loop_pane_dead_arriving_during_settling_skips_llm_call`
    since there's no settling window any more — the relevant race is
    "PANE_DEAD lands while the loop was blocked in wait_for_release."
    """
    # FakeLLM with zero responses — calling it raises "exhausted."
    llm = FakeLLM(responses=[])
    # Default-capacity state so no priming event tips the bucket; the
    # gate blocks until PANE_DEAD lands.
    state = AgentState()
    decisions: list = []
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="")

    async def fire_pane_dead_after_delay():
        # Wait long enough that the loop is parked in wait_for_release.
        await asyncio.sleep(0.05)
        state.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PANE_DEAD, payload={}))

    async with asyncio.TaskGroup() as tg:
        tg.create_task(fire_pane_dead_after_delay())
        tg.create_task(
            asyncio.wait_for(
                r.reason_loop(on_decision=decisions.append, terminate_on_done=True),
                timeout=2.0,
            )
        )

    assert len(decisions) == 1
    assert decisions[0].tool_call.name == "done"
    assert decisions[0].tool_call.args.get("exit_status") == "error"


# --- Anthropic prompt-cache cut points (Phase 1) ---


async def test_reasoner_without_prompt_caching_sends_single_string_user_content():
    """Regression: with prompt_caching off (default), the user message is a
    plain JSON-dumped string — the legacy shape all prior callers expect."""
    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["messages"] = messages
            yield {"type": "tool_use", "name": "observe", "input": {}}

    async def payload() -> dict:
        return {
            "goal": "g",
            "rolling_summary": "r",
            "recent_events": [],
            "current_observation": {},
            "action_history": [],
        }

    state = _make_state()
    r = Reasoner(
        llm=CapturingLLM(),
        state=state,
        build_payload=payload,
        system_prompt="sys",
        prompt_caching=False,
    )
    await r.reason_once()
    user_msg = captured["messages"][1]
    assert user_msg["role"] == "user"
    assert isinstance(user_msg["content"], str)
    # The whole payload (incl. goal) serialises in.
    assert '"goal": "g"' in user_msg["content"]


async def test_reasoner_with_prompt_caching_splits_user_content_with_marker():
    """§6 design: cache cut at [SYSTEM][LAYER 3]. Stable portion (goal,
    rolling_summary) carries `cache_control: ephemeral`; churning portion
    (recent_events, current_observation, action_history) does not."""
    import json as _json

    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["messages"] = messages
            yield {"type": "tool_use", "name": "observe", "input": {}}

    obs = {
        "goal": "install deps",
        "rolling_summary": "prior work summary",
        "recent_events": [{"kind": "prompt_ready"}],
        "current_observation": {"epoch": 3, "visible": "$ "},
        "action_history": [{"tool": "send_text"}],
    }

    async def payload() -> dict:
        return obs

    state = _make_state()
    r = Reasoner(
        llm=CapturingLLM(),
        state=state,
        build_payload=payload,
        system_prompt="sys",
        prompt_caching=True,
    )
    await r.reason_once()

    messages = captured["messages"]
    assert messages[0] == {"role": "system", "content": "sys"}
    user_msg = messages[1]
    assert user_msg["role"] == "user"
    # Content is a list of two text blocks, not a single string.
    assert isinstance(user_msg["content"], list)
    assert len(user_msg["content"]) == 2
    stable, churning = user_msg["content"]
    # Marker is on the stable block.
    assert stable["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in churning
    # Both blocks are anthropic-native text blocks.
    assert stable["type"] == "text"
    assert churning["type"] == "text"
    stable_data = _json.loads(stable["text"])
    churning_data = _json.loads(churning["text"])
    assert set(stable_data.keys()) == {"goal", "rolling_summary"}
    assert stable_data["goal"] == "install deps"
    assert stable_data["rolling_summary"] == "prior work summary"
    assert set(churning_data.keys()) == {
        "recent_events",
        "current_observation",
        "action_history",
    }


async def test_reasoner_prompt_caching_retry_leaves_marker_on_initial_stable():
    """The parser-retry path appends assistant/user messages AFTER the initial
    user message. The original cache_control marker must stay on the initial
    stable block — it's still the only prefix we want cached."""
    malformed = FakeToolCall(name="send_text", args={"_raw": "oops"})
    valid = FakeToolCall(name="send_text", args={"text": "ls"})

    captured_messages_per_call: list[list[dict]] = []

    class CapturingLLM:
        def __init__(self) -> None:
            self._idx = 0

        async def stream(self, *, messages, tools):
            captured_messages_per_call.append(list(messages))
            if self._idx == 0:
                self._idx += 1
                yield {"type": "tool_use", "name": malformed.name, "input": dict(malformed.args)}
                return
            self._idx += 1
            yield {"type": "tool_use", "name": valid.name, "input": dict(valid.args)}

    async def payload() -> dict:
        return {
            "goal": "g",
            "rolling_summary": "r",
            "recent_events": [],
            "current_observation": {},
            "action_history": [],
        }

    state = _make_state()
    r = Reasoner(
        llm=CapturingLLM(),
        state=state,
        build_payload=payload,
        system_prompt="sys",
        prompt_caching=True,
    )
    await r.reason_once()

    # Second call: retry messages appended after the initial user block.
    retry_messages = captured_messages_per_call[1]
    # Initial user message (idx 1) still has the cache_control marker on
    # its stable block.
    initial_user = retry_messages[1]
    assert isinstance(initial_user["content"], list)
    assert initial_user["content"][0]["cache_control"] == {"type": "ephemeral"}
    # Retry messages follow — plain role+content strings, no cache markers.
    assert len(retry_messages) > 2
    for msg in retry_messages[2:]:
        assert isinstance(msg["content"], str)
        assert "cache_control" not in msg


async def test_reason_once_cancellable_with_prompt_caching_sends_split_content():
    """The cancellable path routes through `_build_messages` too — the
    cache-cut shape must show up there, not just in `reason_once`."""
    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["messages"] = messages
            yield {"type": "tool_use", "name": "observe", "input": {}}

    async def payload() -> dict:
        return {
            "goal": "g",
            "rolling_summary": "r",
            "recent_events": [],
            "current_observation": {},
            "action_history": [],
        }

    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    state.interrupt.clear()
    r = Reasoner(
        llm=CapturingLLM(),
        state=state,
        build_payload=payload,
        system_prompt="sys",
        prompt_caching=True,
    )
    decision = await r.reason_once_cancellable()
    assert decision is not None
    user_msg = captured["messages"][1]
    assert isinstance(user_msg["content"], list)
    assert user_msg["content"][0]["cache_control"] == {"type": "ephemeral"}


async def test_reasoner_prompt_caching_keeps_json_parseable_per_block():
    """Each text block must be independently JSON-parseable so a cache read
    + churning-only re-parse is a valid LLM input. A client that happened to
    strip the cache block (e.g. provider without prompt caching) should still
    see well-formed JSON in the churning block alone."""
    import json as _json

    captured: dict = {}

    class CapturingLLM:
        async def stream(self, *, messages, tools):
            captured["messages"] = messages
            yield {"type": "tool_use", "name": "observe", "input": {}}

    async def payload() -> dict:
        return {
            "goal": "g",
            "rolling_summary": "r",
            "recent_events": [{"kind": "prompt_ready"}],
            "current_observation": {"epoch": 1},
            "action_history": [],
        }

    state = _make_state()
    r = Reasoner(
        llm=CapturingLLM(),
        state=state,
        build_payload=payload,
        system_prompt="sys",
        prompt_caching=True,
    )
    await r.reason_once()

    user_msg = captured["messages"][1]
    # Each block independently JSON-parses.
    for block in user_msg["content"]:
        _json.loads(block["text"])  # must not raise


# --- Token-spend telemetry (Phase 1) ---


async def test_reasoner_attaches_usage_to_decision():
    """When the stream yields a usage chunk, the Decision carries UsageStats.

    Token-spend telemetry is the only way to verify that the Anthropic
    prompt-cache cut point (35c2608) is actually hitting cache —
    cache_read_tokens > 0 is the observable signal.
    """
    from tmuxllm.llm import UsageStats

    usage = UsageStats(input_tokens=100, output_tokens=50, cache_read_tokens=40)
    llm = FakeLLM(
        responses=[FakeToolCall(name="observe", args={})],
        usage=usage,
    )
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once()
    assert decision.usage is not None
    assert decision.usage.input_tokens == 100
    assert decision.usage.output_tokens == 50
    assert decision.usage.cache_read_tokens == 40


async def test_reasoner_decision_usage_is_none_when_provider_omits_usage():
    """Control: if the stream never yields a usage chunk (provider doesn't
    report usage), Decision.usage stays None so downstream callers can
    distinguish "no data" from "zero tokens"."""
    llm = FakeLLM(responses=[FakeToolCall(name="observe", args={})])  # no usage
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once()
    assert decision.usage is None


async def test_reasoner_sums_usage_across_parser_retries():
    """A malformed first attempt that retries into success must account for
    BOTH calls' token cost — retries aren't free and the telemetry has to
    reflect that or the cache-hit rate calc lies.
    """
    from tmuxllm.llm import UsageStats

    malformed = FakeToolCall(name="send_text", args={"_raw": "oops"})
    valid = FakeToolCall(name="send_text", args={"text": "ls"})
    llm = FakeLLM(
        responses=[malformed, valid],
        usage=UsageStats(input_tokens=50, output_tokens=10),  # per call
    )
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once()
    assert decision.usage is not None
    # Both calls (malformed + retry) contributed.
    assert decision.usage.input_tokens == 100
    assert decision.usage.output_tokens == 20


async def test_reasoner_cancellable_attaches_usage_to_decision():
    """The real reason_loop path uses reason_once_cancellable — usage must
    land there too, not just in the non-cancellable helper."""
    from tmuxllm.llm import UsageStats

    usage = UsageStats(input_tokens=200, cache_read_tokens=150)
    llm = FakeLLM(
        responses=[FakeToolCall(name="observe", args={})],
        usage=usage,
    )
    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    state.interrupt.clear()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="sys")
    decision = await r.reason_once_cancellable()
    assert decision is not None
    assert decision.usage is not None
    assert decision.usage.input_tokens == 200
    assert decision.usage.cache_read_tokens == 150


async def test_reason_once_cancellable_prefers_consume_when_both_done(monkeypatch):
    """If both consume and watch appear in asyncio.wait's done set (scheduler
    race), consume's Decision must win over returning None."""
    import tmuxllm.reasoner as reasoner_mod

    state = _make_state()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))

    async def racy_payload():
        # Bump epoch during build → watch will exit immediately once started.
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))
        return {"goal": "x"}

    llm = FakeLLM(responses=[FakeToolCall(name="wait", args={})])
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=racy_payload,
        system_prompt="",
        settling_window_s=0.01,
    )

    # Force BOTH tasks into `done` by waiting for ALL_COMPLETED.
    real_wait = asyncio.wait

    async def wait_all(tasks, **_kwargs):
        return await real_wait(tasks, return_when=asyncio.ALL_COMPLETED)

    monkeypatch.setattr(reasoner_mod.asyncio, "wait", wait_all)

    decision = await r.reason_once_cancellable()
    assert decision is not None, "both-done race should prefer consume's Decision"
    assert decision.tool_call.name == "wait"


# --- LLMCallRecord telemetry ---


async def test_reasoner_emits_llm_call_record_on_success():
    """Each successful LLM stream emits exactly one LLMCallRecord to the
    configured sink, carrying component='reasoner', the model identifier,
    the observed usage, and a non-negative elapsed_s. This is the load-
    bearing trace event for cost attribution."""
    from tmuxllm.llm import LLMCallRecord, UsageStats

    received: list[LLMCallRecord] = []
    llm = FakeLLM(
        responses=[FakeToolCall(name="send_text", args={"text": "ls"})],
        usage=UsageStats(input_tokens=42, output_tokens=7, cache_read_tokens=10),
    )
    state = _make_state()
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="you are",
        on_llm_call=received.append,
        model="anthropic/claude-opus-4-7",
    )
    await r.reason_once()
    assert len(received) == 1
    rec = received[0]
    assert rec.component == "reasoner"
    assert rec.model == "anthropic/claude-opus-4-7"
    assert rec.usage.input_tokens == 42
    assert rec.usage.output_tokens == 7
    assert rec.usage.cache_read_tokens == 10
    assert rec.ok is True
    assert rec.error is None
    assert rec.elapsed_s >= 0


async def test_reasoner_no_sink_means_no_telemetry_overhead():
    """When `on_llm_call=None`, the Reasoner does not emit LLMCallRecord —
    the trace sink is opt-in. A test stub with no sink must complete a
    reason_once cycle without raising or stalling."""
    llm = FakeLLM(responses=[FakeToolCall(name="observe", args={})])
    state = _make_state()
    r = Reasoner(llm=llm, state=state, build_payload=stub_payload, system_prompt="")
    decision = await r.reason_once()
    assert decision.tool_call.name == "observe"


async def test_reasoner_emits_llm_call_record_on_exception():
    """When the LLM stream raises, the Reasoner still emits one
    LLMCallRecord with ok=False and error set, then re-raises. Telemetry
    must capture failures so the trace shows what was attempted, not
    just what succeeded."""
    import pytest

    from tmuxllm.llm import LLMCallRecord

    class FailingLLM:
        async def stream(self, *, messages, tools):
            yield {"type": "text_delta", "text": "x"}
            raise RuntimeError("provider boom")

    received: list[LLMCallRecord] = []
    state = _make_state()
    r = Reasoner(
        llm=FailingLLM(),
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        on_llm_call=received.append,
        model="anthropic/claude-opus-4-7",
    )
    with pytest.raises(RuntimeError, match="provider boom"):
        await r.reason_once()
    assert len(received) == 1
    rec = received[0]
    assert rec.ok is False
    assert rec.error is not None
    assert "provider boom" in rec.error


async def test_reasoner_sink_exception_is_swallowed():
    """A sink that raises must not crash the agent loop. Telemetry is
    best-effort by contract — an external observer's bug is contained."""

    def boom(record):
        raise RuntimeError("sink crashed")

    llm = FakeLLM(responses=[FakeToolCall(name="observe", args={})])
    state = _make_state()
    r = Reasoner(
        llm=llm,
        state=state,
        build_payload=stub_payload,
        system_prompt="",
        on_llm_call=boom,
        model="anthropic/claude-opus-4-7",
    )
    decision = await r.reason_once()  # must not raise
    assert decision.tool_call.name == "observe"
