from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState, ShishiOdoshiBucket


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


async def test_priority_flag_initially_cleared():
    s = AgentState()
    assert not s.priority.is_set()


async def test_priority_event_sets_priority_flag():
    """Events marked `payload["priority"]=True` (e.g. sudo Password: match) must
    set the priority flag so the reasoner can bypass its settling window."""
    s = AgentState()
    ev = Event(ts=0, tier=Tier.HIGH, kind=Kind.PATTERN_MATCH, payload={"priority": True})
    s.push(ev)
    assert s.priority.is_set()


async def test_non_priority_event_does_not_set_priority_flag():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert not s.priority.is_set()


async def test_low_tier_priority_event_does_not_set_priority_flag():
    """Priority bypass only makes sense when epoch also advances — a LOW-tier
    event with priority=True would let the reasoner wake without a fresh
    epoch, so the Dispatcher would reject the decision as STALE. Priority
    must only ride HIGH-tier events."""
    s = AgentState()
    ev = Event(
        ts=0,
        tier=Tier.LOW,
        kind=Kind.ACTIVITY,
        payload={"priority": True, "rate_hz": 1},
    )
    s.push(ev)
    assert not s.priority.is_set()


async def test_pane_dead_flag_initially_false():
    s = AgentState()
    assert s.pane_dead is False


async def test_pane_dead_event_sets_sticky_flag():
    """PANE_DEAD is a terminal state; the flag is the reasoner's termination
    signal and must survive subsequent events that push PANE_DEAD out of the
    bounded event log."""
    s = AgentState()
    s.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PANE_DEAD, payload={}))
    assert s.pane_dead is True


async def test_pane_dead_flag_survives_event_log_eviction():
    s = AgentState(max_events=3)
    s.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PANE_DEAD, payload={}))
    # Flood the log past its bound so PANE_DEAD gets evicted.
    for i in range(5):
        s.push(Event(ts=i + 1, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    assert not any(e.kind is Kind.PANE_DEAD for e in s.recent_events())
    # Flag stays set.
    assert s.pane_dead is True


async def test_non_pane_dead_event_does_not_set_flag():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.pane_dead is False


async def test_noise_priority_event_is_still_dropped():
    """A NOISE event with priority=True must still be dropped — priority doesn't
    override noise filtering. (Defence against a misconfigured pattern.)"""
    s = AgentState()
    ev = Event(
        ts=0, tier=Tier.NOISE, kind=Kind.PATTERN_MATCH, payload={"priority": True}
    )
    s.push(ev)
    assert not s.priority.is_set()
    assert len(s.recent_events()) == 0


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


def test_low_tier_burst_tips_bucket_bounded():
    """10 LOW events with cap=3, leak=0, no watchdog → tips at drip 3/6/9 → epoch=3."""
    s = AgentState(bucket=ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0, max_wait_s=1e9))
    for _ in range(10):
        s.push(mk(Kind.ACTIVITY, Tier.LOW))
    assert s.epoch == 3


def test_high_tier_drains_bucket(monkeypatch):
    """A HIGH-tier event must drain pending LOW weight so the watchdog can't
    re-tip for the same reasoning cycle after an instant-tip already fired."""
    import tmuxllm.state as state_mod

    mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: mono[0])

    s = AgentState(bucket=ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=1.0))
    # Build up pending LOW weight, then fire HIGH before watchdog.
    mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW))
    mono[0] = 0.5
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.epoch == 1
    # Advance past max_wait; without the drain the watchdog would tip here.
    mono[0] = 2.0
    assert s.tick() is False
    assert s.epoch == 1


async def test_low_tier_burst_sets_interrupt_flag():
    s = AgentState(bucket=ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0))
    assert not s.interrupt.is_set()
    for _ in range(5):
        s.push(mk(Kind.ACTIVITY, Tier.LOW))
    assert s.interrupt.is_set()


def test_tick_fires_max_wait_watchdog(monkeypatch):
    """With leak disabled and a small max_wait, a single low-tier drip
    followed by a late tick triggers the watchdog."""
    import tmuxllm.state as state_mod

    mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: mono[0])

    s = AgentState(bucket=ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=1.0))
    mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY, Tier.LOW))
    assert s.epoch == 0
    mono[0] = 0.5
    assert s.tick() is False
    assert s.epoch == 0
    mono[0] = 1.0
    assert s.tick() is True
    assert s.epoch == 1


def test_tick_is_noop_when_bucket_empty():
    s = AgentState()
    assert s.tick(now_mono=0.0) is False
    assert s.tick(now_mono=1_000_000.0) is False
    assert s.epoch == 0


def test_initial_total_usage_is_zero():
    """Running token total starts empty — zero-field UsageStats, not None,
    so callers can sum into it unconditionally without a None-check."""
    from tmuxllm.llm import UsageStats

    s = AgentState()
    assert s.total_usage == UsageStats()


def test_add_usage_accumulates_across_calls():
    """Each decision's usage feeds into the running total via add_usage."""
    from tmuxllm.llm import UsageStats

    s = AgentState()
    s.add_usage(UsageStats(input_tokens=10, output_tokens=5))
    s.add_usage(UsageStats(input_tokens=3, cache_read_tokens=100))
    assert s.total_usage.input_tokens == 13
    assert s.total_usage.output_tokens == 5
    assert s.total_usage.cache_read_tokens == 100
    assert s.total_usage.cache_creation_tokens == 0


def test_add_usage_tolerates_none():
    """Providers that don't report usage surface as None on Decision.usage —
    add_usage(None) is a no-op so callers don't have to branch."""
    from tmuxllm.llm import UsageStats

    s = AgentState()
    s.add_usage(None)
    s.add_usage(UsageStats(input_tokens=7))
    s.add_usage(None)
    assert s.total_usage.input_tokens == 7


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
