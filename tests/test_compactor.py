from tmuxllm.compactor import compact_spans
from tmuxllm.events import Event, Kind, Tier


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
