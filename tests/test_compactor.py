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
    now = time.time()
    # Old batch
    state.push(
        Event(
            ts=now - 10,
            tier=Tier.HIGH,
            kind=Kind.CMD_CHANGE,
            payload={"to": "alpha"},
        )
    )
    comp = BackgroundCompactor(state, max_age_s=5.0, poll_s=0.01)
    task = asyncio.create_task(comp.run())
    await asyncio.sleep(0.05)
    first = state.rolling_summary
    assert "alpha" in first

    # Push another old event; it must trigger another append.
    state.push(
        Event(
            ts=now - 9,
            tier=Tier.HIGH,
            kind=Kind.CMD_CHANGE,
            payload={"to": "beta"},
        )
    )
    await asyncio.sleep(0.05)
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
