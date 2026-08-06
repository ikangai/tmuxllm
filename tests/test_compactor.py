import asyncio
import time

from tmuxllm.compactor import BackgroundCompactor, compact_spans
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState


def ev(kind: Kind, ts: float, **payload) -> Event:
    return Event(ts=ts, tier=Tier.HIGH, kind=kind, payload=payload)


def test_empty_returns_empty_string():
    assert compact_spans([]) == ""


def test_single_span_summarises():
    evicted = [
        ev(Kind.CMD_CHANGE, 1.0, to="npm"),
        ev(Kind.ACTIVITY, 1.5),
        ev(Kind.PROMPT_READY, 5.0),
    ]
    out = compact_spans(evicted)
    assert "cmd=npm" in out
    assert "events=" in out


def test_multiple_spans_produce_multiple_lines():
    evicted = [
        ev(Kind.CMD_CHANGE, 1.0, to="npm"),
        ev(Kind.PROMPT_READY, 3.0),
        ev(Kind.CMD_CHANGE, 4.0, to="pytest"),
        ev(Kind.PATTERN_MATCH, 4.5, name="error", count=2),
        ev(Kind.PROMPT_READY, 9.0),
    ]
    lines = compact_spans(evicted).splitlines()
    assert len(lines) == 2
    assert "pytest" in lines[1]
    assert "error" in lines[1]


def test_regex_hit_counts_aggregate_per_span():
    evicted = [
        ev(Kind.CMD_CHANGE, 1.0, to="make"),
        ev(Kind.PATTERN_MATCH, 2.0, name="error", count=3),
        ev(Kind.PATTERN_MATCH, 3.0, name="error", count=5),
        ev(Kind.PATTERN_MATCH, 4.0, name="fatal", count=1),
    ]
    out = compact_spans(evicted)
    assert "error x8" in out
    assert "fatal x1" in out


def test_span_without_cmd_change_uses_question_mark():
    evicted = [
        ev(Kind.ACTIVITY, 1.0),
        ev(Kind.PROMPT_READY, 2.0),
    ]
    out = compact_spans(evicted)
    assert "cmd=?" in out
    assert "events=2" in out


def test_relative_timestamp_present():
    evicted = [ev(Kind.CMD_CHANGE, 42.0, to="x")]
    out = compact_spans(evicted)
    assert "T-" in out


# --- BackgroundCompactor tests ---


async def test_compactor_summarises_when_log_grows():
    state = AgentState(max_events=5)
    t0 = time.time() - 10
    for i in range(10):
        state.push(
            Event(
                ts=t0 + i * 0.01,
                tier=Tier.HIGH,
                kind=Kind.CMD_CHANGE,
                payload={"to": "x"},
            )
        )
    comp = BackgroundCompactor(state, max_age_s=0.05, poll_s=0.02)
    task = asyncio.create_task(comp.run())
    # Give the compactor a few ticks.
    await asyncio.sleep(0.15)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert "cmd=x" in state.rolling_summary


async def test_compactor_appends_multiple_batches():
    """Two separate eviction batches should produce two separated lines."""
    state = AgentState()
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "alpha"}))
    # max_age short enough that push_mono goes stale within a poll cycle.
    comp = BackgroundCompactor(state, max_age_s=0.01, poll_s=0.005)
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.1)
    assert "alpha" in state.rolling_summary

    state.push(Event(ts=2.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "beta"}))
    await asyncio.sleep(0.1)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert "alpha" in state.rolling_summary
    assert "beta" in state.rolling_summary
    # Two separate append operations should produce 2 lines.
    assert state.rolling_summary.count("\n") >= 1


async def test_compactor_stop_is_clean():
    state = AgentState()
    comp = BackgroundCompactor(state, max_age_s=60.0, poll_s=1.0)
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.02)
    comp.stop()
    # Must not wait full poll_s.
    await asyncio.wait_for(task, timeout=0.5)


async def test_compactor_does_nothing_when_no_eviction():
    state = AgentState()
    now = time.time()
    state.push(Event(ts=now, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "fresh"}))
    comp = BackgroundCompactor(state, max_age_s=60.0, poll_s=0.01)
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    # Nothing evicted (event is too young).
    assert state.rolling_summary == ""


# --- Haiku semantic-compaction fallback (design §7 (z), deferred in Phase 0) ---


async def test_compactor_without_summariser_is_unchanged():
    """Regression guard: a compactor built without a summariser must keep
    the deterministic-only behaviour that all prior tests rely on."""
    state = AgentState()
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "x"}))
    comp = BackgroundCompactor(state, max_age_s=0.01, poll_s=0.005, summariser=None)
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    # Deterministic summary produced; nothing else touched.
    assert "cmd=x" in state.rolling_summary


async def test_compactor_summariser_fires_when_rolling_summary_exceeds_trigger():
    """Once the deterministic summary crosses the size budget, the summariser
    is invoked with the current rolling_summary and its return value replaces
    it. Runs in background so the compactor's own tick isn't blocked."""
    state = AgentState()
    state.rolling_summary = "x" * 100  # well over the trigger below
    called_with: list[str] = []

    async def fake_summariser(rolling: str) -> str | None:
        called_with.append(rolling)
        return "COMPRESSED"

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.01,
        summariser=fake_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.1)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)

    assert called_with == ["x" * 100]
    assert state.rolling_summary == "COMPRESSED"


async def test_compactor_summariser_below_trigger_is_not_called():
    state = AgentState()
    state.rolling_summary = "short"
    called = []

    async def fake_summariser(rolling: str) -> str | None:
        called.append(rolling)
        return "COMPRESSED"

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.01,
        summariser=fake_summariser,
        summariser_trigger_chars=100,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert called == []
    assert state.rolling_summary == "short"


async def test_compactor_summariser_failure_preserves_summary():
    """If the summariser returns None (rate-limit, auth failure, network),
    the deterministic rolling_summary must be preserved intact so the next
    attempt has the same-or-larger input to try again."""
    state = AgentState()
    state.rolling_summary = "x" * 200
    attempts = []

    async def failing_summariser(rolling: str) -> str | None:
        attempts.append(rolling)
        return None  # simulate rate-limit / auth failure

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.02,
        summariser=failing_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.08)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert state.rolling_summary == "x" * 200  # untouched
    assert attempts, "summariser should have been called at least once"


async def test_compactor_summariser_exception_does_not_crash_loop():
    """Telemetry-grade resilience — any exception from the summariser must
    be swallowed so a buggy provider/network can't take down the agent."""
    state = AgentState()
    state.rolling_summary = "x" * 200

    async def crashy_summariser(rolling: str) -> str | None:
        raise RuntimeError("provider exploded")

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.02,
        summariser=crashy_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.08)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    # Compactor loop survived; rolling_summary untouched.
    assert state.rolling_summary == "x" * 200


async def test_compactor_single_summariser_in_flight():
    """Multiple poll ticks while one Haiku call is still running must not
    spawn concurrent summarisations — wasteful and introduces races on
    state.rolling_summary."""
    state = AgentState()
    state.rolling_summary = "x" * 200
    call_count = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_summariser(rolling: str) -> str | None:
        nonlocal call_count
        call_count += 1
        started.set()
        await release.wait()
        return "COMPRESSED"

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.005,  # many ticks during the blocked summariser
        summariser=slow_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await started.wait()
    # Ensure several poll iterations have happened while the summariser is blocked.
    await asyncio.sleep(0.05)
    assert call_count == 1, f"expected exactly one in-flight summariser, got {call_count}"
    release.set()
    # Let the call finish, then stop.
    await asyncio.sleep(0.02)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)


async def test_compactor_summariser_preserves_tail_appended_during_call():
    """Race: deterministic compactor appends to rolling_summary while Haiku is
    running. When Haiku returns, we must NOT lose the tail the deterministic
    compactor added — only replace the prefix that Haiku actually summarised.
    """
    state = AgentState()
    base_summary = "A" * 200
    state.rolling_summary = base_summary
    tail_marker = "\nTAIL_APPENDED_DURING_HAIKU"
    release = asyncio.Event()

    async def blocked_summariser(rolling: str) -> str | None:
        await release.wait()
        return "SUMMARY"

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.005,
        summariser=blocked_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    # Give the summariser a moment to start, capture rolling_summary.
    await asyncio.sleep(0.02)
    # Simulate the deterministic compactor appending new content mid-call.
    state.rolling_summary = base_summary + tail_marker
    # Now let Haiku return its compressed prefix.
    release.set()
    await asyncio.sleep(0.05)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    # The prefix got replaced; the tail survived.
    assert state.rolling_summary == "SUMMARY" + tail_marker


async def test_compactor_stop_cancels_pending_summariser():
    """On stop(), an in-flight Haiku call must be cancelled so the compactor
    shuts down promptly rather than waiting for a 30s LLM timeout."""
    state = AgentState()
    state.rolling_summary = "x" * 200
    cancelled = asyncio.Event()

    async def never_returns(rolling: str) -> str | None:
        try:
            await asyncio.sleep(10)  # much longer than the test
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return None

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.01,
        summariser=never_returns,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    comp.stop()
    # Must shut down within a reasonable window, NOT 10s.
    await asyncio.wait_for(task, timeout=1.0)
    assert cancelled.is_set()


async def test_compactor_second_summariser_fires_after_first_completes():
    """After a summarisation finishes, the `_summarise_task` slot must free
    up so a later trigger (summary grew further) dispatches a new call.
    Regression guard: an accidental never-reset would keep the single-in-
    flight guard stuck permanently after the first call."""
    state = AgentState()
    state.rolling_summary = "A" * 200
    call_count = 0

    async def fast_summariser(rolling: str) -> str | None:
        nonlocal call_count
        call_count += 1
        # Return something below the trigger so _last_summarised_len
        # is small and the next growth will retrigger.
        return "X"

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.01,
        summariser=fast_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())

    # Wait for the first summariser to finish (rolling_summary becomes "X").
    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and call_count < 1:  # noqa: ASYNC110
        await asyncio.sleep(0.005)
    assert call_count == 1

    # Now grow the summary again past the trigger.
    state.rolling_summary = "B" * 300
    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and call_count < 2:  # noqa: ASYNC110
        await asyncio.sleep(0.005)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert call_count >= 2, f"second summariser call never fired; got {call_count}"


async def test_compactor_no_retrigger_when_summary_stays_above_threshold():
    """Back-off: if Haiku's compressed output is STILL above the trigger
    (legitimately rich session), the next poll must NOT spawn another
    call. Only genuine growth past the last-summarised length re-triggers.
    Without this guard we'd burn one Haiku call per poll_s forever."""
    state = AgentState()
    state.rolling_summary = "A" * 300
    call_count = 0

    async def noop_summariser(rolling: str) -> str | None:
        nonlocal call_count
        call_count += 1
        # Return a compressed summary that's STILL over the 50-char trigger.
        return "X" * 100

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.005,  # many ticks during the test window
        summariser=noop_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    # Let many polls happen.
    await asyncio.sleep(0.1)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    # Exactly one summarisation despite many polls over-trigger.
    assert call_count == 1, (
        f"expected exactly one call (back-off), got {call_count} — "
        f"the oscillation guard is not working"
    )


async def test_compactor_retriggers_only_after_further_growth():
    """Positive case for the back-off watermark: after a summarisation
    whose output is over-trigger, re-spawn only when the summary grows
    strictly larger than the last summarised length."""
    state = AgentState()
    state.rolling_summary = "A" * 200
    call_count = 0

    async def halving_summariser(rolling: str) -> str | None:
        nonlocal call_count
        call_count += 1
        # Compress to half length; still over the 50-char trigger.
        return "X" * (len(rolling) // 2)

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.005,
        summariser=halving_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())

    # First call runs, rolling becomes "X" * 100.
    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and call_count < 1:  # noqa: ASYNC110
        await asyncio.sleep(0.005)
    assert call_count == 1

    # Still over trigger but not grown → back-off holds.
    await asyncio.sleep(0.05)
    assert call_count == 1

    # Explicit growth past the last summarised length.
    state.rolling_summary = "B" * 300
    deadline = asyncio.get_running_loop().time() + 1.0
    while asyncio.get_running_loop().time() < deadline and call_count < 2:  # noqa: ASYNC110
        await asyncio.sleep(0.005)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert call_count == 2


async def test_compactor_no_op_when_summariser_returns_empty_string():
    """Empty-string return must be treated as "no useful compression", same
    as None — don't blank the rolling_summary on a confused LLM."""
    state = AgentState()
    state.rolling_summary = "x" * 200

    async def empty_summariser(rolling: str) -> str | None:
        return "   \n  "  # whitespace-only

    comp = BackgroundCompactor(
        state,
        max_age_s=60.0,
        poll_s=0.01,
        summariser=empty_summariser,
        summariser_trigger_chars=50,
    )
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    comp.stop()
    await asyncio.wait_for(task, timeout=1.0)
    assert state.rolling_summary == "x" * 200


# --- make_haiku_summariser factory (thin wrapper over litellm.acompletion) ---


async def test_make_haiku_summariser_calls_litellm_with_config(monkeypatch):
    from tmuxllm.compactor import make_haiku_summariser

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        class _Msg:
            content = "COMPRESSED"

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()

    import litellm

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    summariser = make_haiku_summariser(
        model="anthropic/claude-haiku-4-5",
        api_base=None,
        api_key="sk-fake",
        timeout_s=15.0,
    )
    out = await summariser("long rolling summary")
    assert out == "COMPRESSED"
    assert captured["model"] == "anthropic/claude-haiku-4-5"
    assert captured["api_key"] == "sk-fake"
    assert captured["timeout"] == 15.0
    assert any(m["role"] == "system" for m in captured["messages"])
    assert any("long rolling summary" in m["content"] for m in captured["messages"])


async def test_make_haiku_summariser_returns_none_on_exception(monkeypatch):
    """Provider errors (rate-limit, auth, network) must degrade to None so
    the compactor keeps the deterministic summary until the next attempt."""
    from tmuxllm.compactor import make_haiku_summariser

    async def exploding_acompletion(**kwargs):
        raise RuntimeError("429 rate limited")

    import litellm

    monkeypatch.setattr(litellm, "acompletion", exploding_acompletion)

    summariser = make_haiku_summariser(model="anthropic/claude-haiku-4-5")
    out = await summariser("x" * 100)
    assert out is None


async def test_make_haiku_summariser_returns_none_on_non_string_content(monkeypatch):
    """Defensive: some providers return structured content blocks. Until we
    support those, treat non-string responses as a failure so we don't
    poison rolling_summary."""
    from tmuxllm.compactor import make_haiku_summariser

    async def fake_acompletion(**kwargs):
        class _Msg:
            content = [{"type": "text", "text": "structured"}]  # not a str

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()

    import litellm

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    summariser = make_haiku_summariser(model="anthropic/claude-haiku-4-5")
    out = await summariser("x" * 100)
    assert out is None


# --- LLMCallRecord telemetry on the summariser path ---


async def test_make_haiku_summariser_emits_llm_call_record_on_success(monkeypatch):
    """Successful summariser invocations emit one LLMCallRecord with
    component='compactor', the configured model, ok=True, and usage
    pulled from the LiteLLM response. Without this, long sessions burn
    Haiku tokens invisibly — the trace must surface them."""
    from tmuxllm.compactor import make_haiku_summariser
    from tmuxllm.llm import LLMCallRecord

    async def fake_acompletion(**kwargs):
        class _Msg:
            content = "COMPRESSED"

        class _Choice:
            message = _Msg()

        class _Usage(dict):
            pass

        class _Resp:
            choices = [_Choice()]
            usage = {"input_tokens": 200, "output_tokens": 30}

        return _Resp()

    import litellm

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    received: list[LLMCallRecord] = []
    summariser = make_haiku_summariser(
        model="anthropic/claude-haiku-4-5",
        on_llm_call=received.append,
    )
    out = await summariser("rolling summary text")
    assert out == "COMPRESSED"
    assert len(received) == 1
    rec = received[0]
    assert rec.component == "compactor"
    assert rec.model == "anthropic/claude-haiku-4-5"
    assert rec.usage.input_tokens == 200
    assert rec.usage.output_tokens == 30
    assert rec.ok is True
    assert rec.error is None


async def test_make_haiku_summariser_emits_record_on_litellm_error(monkeypatch):
    """When LiteLLM raises, the summariser still emits one LLMCallRecord
    with ok=False so the trace shows the failed Haiku attempt — and then
    returns None as before so the deterministic summary remains in use."""
    from tmuxllm.compactor import make_haiku_summariser
    from tmuxllm.llm import LLMCallRecord

    async def exploding_acompletion(**kwargs):
        raise RuntimeError("429 rate limited")

    import litellm

    monkeypatch.setattr(litellm, "acompletion", exploding_acompletion)

    received: list[LLMCallRecord] = []
    summariser = make_haiku_summariser(
        model="anthropic/claude-haiku-4-5",
        on_llm_call=received.append,
    )
    out = await summariser("x" * 100)
    assert out is None
    assert len(received) == 1
    rec = received[0]
    assert rec.ok is False
    assert rec.error is not None
    assert "429" in rec.error


async def test_make_haiku_summariser_no_sink_is_silent(monkeypatch):
    """When `on_llm_call=None`, the summariser does not crash and emits
    nothing. Backwards compat with existing callers that don't opt into
    telemetry."""
    from tmuxllm.compactor import make_haiku_summariser

    async def fake_acompletion(**kwargs):
        class _Msg:
            content = "ok"

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]

        return _Resp()

    import litellm

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    summariser = make_haiku_summariser(model="anthropic/claude-haiku-4-5")
    out = await summariser("x" * 100)
    assert out == "ok"
