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


def test_evict_older_than_returns_and_drops(monkeypatch):
    """Eviction uses monotonic push-time, independent of Event.ts."""
    import tmuxllm.state as state_mod

    now_mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: now_mono[0])

    s = AgentState()
    now_mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=100.0))
    now_mono[0] = 8.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=200.0))
    now_mono[0] = 10.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=300.0))

    now_mono[0] = 12.0
    evicted = list(s.evict_older_than(max_age_s=5.0))
    # Only the event pushed at mono=0.0 is >5s old (age=12.0).
    # The ones at mono=8.0 (age=4.0) and mono=10.0 (age=2.0) stay.
    assert [e.ts for e in evicted] == [100.0]
    assert [e.ts for e in s.recent_events()] == [200.0, 300.0]


def test_evict_unaffected_by_wallclock_jump(monkeypatch):
    """Wall-clock going backward (NTP resync) must NOT prevent eviction."""
    import tmuxllm.state as state_mod

    mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: mono[0])

    s = AgentState()
    mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=1_000_000_000.0))
    # Even if Event.ts were misleading, monotonic time advances.
    mono[0] = 10.0
    evicted = list(s.evict_older_than(max_age_s=5.0))
    assert len(evicted) == 1
