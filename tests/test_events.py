from tmuxllm.events import Event, Kind, Tier


def test_event_basic_construction():
    ev = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={})
    assert ev.tier is Tier.HIGH
    assert ev.kind is Kind.PROMPT_READY


def test_event_ordering_by_ts():
    a = Event(ts=1.0, tier=Tier.LOW, kind=Kind.ACTIVITY, payload={})
    b = Event(ts=2.0, tier=Tier.LOW, kind=Kind.ACTIVITY, payload={})
    assert sorted([b, a]) == [a, b]


def test_event_eq_distinguishes_kind():
    a = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={})
    b = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.ACTIVITY, payload={})
    assert a != b


def test_event_eq_distinguishes_tier():
    a = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.ACTIVITY, payload={})
    b = Event(ts=1.0, tier=Tier.LOW, kind=Kind.ACTIVITY, payload={})
    assert a != b


def test_event_eq_distinguishes_payload():
    a = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={"x": 1})
    b = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={"x": 2})
    assert a != b
