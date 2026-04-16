from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState


def mk(kind: Kind, tier: Tier = Tier.HIGH, ts: float = 0.0) -> Event:
    return Event(ts=ts, tier=tier, kind=kind, payload={})


def test_initial_epoch_is_zero():
    s = AgentState()
    assert s.epoch == 0


def test_high_tier_event_bumps_epoch():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.epoch == 1


def test_low_tier_event_does_not_bump_epoch():
    s = AgentState()
    s.push(mk(Kind.ACTIVITY, Tier.LOW))
    assert s.epoch == 0


def test_noise_tier_event_is_dropped():
    s = AgentState()
    s.push(mk(Kind.ACTIVITY, Tier.NOISE))
    assert len(s.recent_events()) == 0


def test_event_log_bounded():
    s = AgentState(max_events=3)
    for i in range(5):
        s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=float(i)))
    assert [e.ts for e in s.recent_events()] == [2.0, 3.0, 4.0]


async def test_high_tier_sets_interrupt_flag():
    s = AgentState()
    assert not s.interrupt.is_set()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.interrupt.is_set()


async def test_clear_interrupt_does_not_roll_back_epoch():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    ep = s.epoch
    s.interrupt.clear()
    assert s.epoch == ep


def test_evict_older_than_returns_and_drops():
    s = AgentState()
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=0.0))
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=10.0))
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=20.0))
    evicted = list(s.evict_older_than(max_age_s=5.0, now=12.0))
    # Events older than 12.0 - 5.0 = 7.0 get evicted: ts=0.0 only (10.0 and 20.0 are younger).
    assert [e.ts for e in evicted] == [0.0]
    assert [e.ts for e in s.recent_events()] == [10.0, 20.0]
