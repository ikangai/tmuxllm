from tmuxllm.bucket import BucketRelease
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState, ShishiOdoshiBucket


def mk(kind: Kind, tier: Tier = Tier.LOW, ts: float = 0.0) -> Event:
    return Event(ts=ts, tier=tier, kind=kind, payload={})


def _small_state() -> AgentState:
    """AgentState with a tiny-capacity bucket for tests that want an
    individual event to tip. Default capacity=10 with current
    `_KIND_BASELINE` (PROMPT_READY=2.0) means a single event won't tip;
    tests that exercise the tip path either drip multiple events or use
    this fixture."""
    return AgentState(bucket=ShishiOdoshiBucket(capacity=2.0, leak_rate=0.0, max_wait_s=1e9))


def test_initial_epoch_is_zero():
    s = AgentState()
    assert s.epoch == 0


def test_event_drips_accumulate_and_tip_epoch_bump():
    """Under the bucket-as-content-carrier design, a single PROMPT_READY
    no longer immediately bumps the epoch — it drips 2.0 weight into a
    capacity-10 bucket. Six PROMPT_READYs accumulate to 12 → tips →
    epoch=1. (Five would technically reach 10, but real-time leak between
    pushes shaves microseconds off, so we drip with margin.)

    Replaces `test_high_tier_event_bumps_epoch` from the structural-HIGH
    era."""
    s = AgentState()
    for _ in range(6):
        s.push(mk(Kind.PROMPT_READY))
    assert s.epoch == 1


def test_single_event_below_capacity_does_not_tip():
    """A single event whose score is below capacity does not bump
    epoch. Replaces the old `test_low_tier_event_does_not_bump_epoch`
    — the constraint is now numeric (score < capacity), not structural
    (tier == LOW)."""
    s = AgentState()
    s.push(mk(Kind.ACTIVITY))  # score 0.1, well below capacity 10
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


async def test_tip_sets_interrupt_flag():
    """When the bucket tips (here forced via small capacity), the
    interrupt flag is set so the reasoner's settling gate knows fresh
    state arrived. Replaces `test_high_tier_sets_interrupt_flag`."""
    s = _small_state()
    assert not s.interrupt.is_set()
    s.push(mk(Kind.PROMPT_READY))  # 2.0 ≥ capacity 2.0 → tips
    assert s.interrupt.is_set()


async def test_priority_flag_initially_cleared():
    s = AgentState()
    assert not s.priority.is_set()


async def test_priority_event_sets_priority_flag():
    """Events marked `payload["priority"]=True` (e.g. sudo Password: match) must
    set the priority flag so the reasoner can bypass its settling window.

    Under the new design, priority also force-releases the bucket → the
    epoch advances on the same push, preserving the invariant that
    priority signals always co-occur with a fresh epoch."""
    s = AgentState()
    ev = Event(ts=0, tier=Tier.LOW, kind=Kind.PATTERN_MATCH, payload={"priority": True})
    s.push(ev)
    assert s.priority.is_set()
    assert s.epoch == 1  # force_release bumped epoch


async def test_non_priority_event_below_capacity_does_not_set_priority_flag():
    """Plain non-priority events flow through the bucket and only tip on
    capacity; the priority flag stays cleared regardless."""
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY))
    assert not s.priority.is_set()


async def test_pane_dead_flag_initially_false():
    s = AgentState()
    assert s.pane_dead is False


async def test_pane_dead_event_sets_sticky_flag():
    """PANE_DEAD is a terminal state; the flag is the reasoner's
    termination signal. PANE_DEAD also routes via the priority path
    (force_release) so the reasoner wakes immediately — pane death must
    not wait on max_wait."""
    s = AgentState()
    s.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PANE_DEAD, payload={}))
    assert s.pane_dead is True
    assert s.epoch == 1  # force_release bumped epoch


async def test_pane_dead_flag_survives_event_log_eviction():
    s = AgentState(max_events=3)
    s.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PANE_DEAD, payload={}))
    # Flood the log past its bound so PANE_DEAD gets evicted.
    for i in range(5):
        s.push(Event(ts=i + 1, tier=Tier.LOW, kind=Kind.PROMPT_READY, payload={}))
    assert not any(e.kind is Kind.PANE_DEAD for e in s.recent_events())
    # Flag stays set.
    assert s.pane_dead is True


async def test_non_pane_dead_event_does_not_set_flag():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY))
    assert s.pane_dead is False


async def test_noise_priority_event_is_still_dropped():
    """A NOISE event with priority=True must still be dropped — priority doesn't
    override noise filtering. (Defence against a misconfigured pattern.)"""
    s = AgentState()
    ev = Event(ts=0, tier=Tier.NOISE, kind=Kind.PATTERN_MATCH, payload={"priority": True})
    s.push(ev)
    assert not s.priority.is_set()
    assert len(s.recent_events()) == 0


async def test_clear_interrupt_does_not_roll_back_epoch():
    s = _small_state()
    s.push(mk(Kind.PROMPT_READY))  # tips small bucket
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


def test_event_burst_tips_bucket_bounded():
    """30 ACTIVITY events with cap=3, leak=0 → score 0.1 each → 30×0.1=3.0
    drips into a bucket of capacity 3.0 → tips exactly once.

    Renamed from `test_low_tier_burst_tips_bucket_bounded` — the test
    now exercises the new score-based accumulation rather than the
    historical 1-weight-per-LOW-event behaviour."""
    s = AgentState(bucket=ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0, max_wait_s=1e9))
    for _ in range(30):
        s.push(mk(Kind.ACTIVITY))
    assert s.epoch == 1


def test_priority_event_drains_pending_bucket_weight(monkeypatch):
    """Priority events force-release the bucket — accumulated drips ride
    out alongside the priority drip, the level resets, and the watchdog
    cannot re-fire for the same reasoning cycle.

    Replaces `test_high_tier_drains_bucket`; the old test relied on
    HIGH-tier bypass which no longer exists."""
    import tmuxllm.state as state_mod

    mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: mono[0])

    s = AgentState(bucket=ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=1.0))
    mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY))
    mono[0] = 0.5
    # Priority pattern hit force-releases the bucket → epoch bumps.
    s.push(Event(ts=0.5, tier=Tier.LOW, kind=Kind.PATTERN_MATCH, payload={"priority": True}))
    assert s.epoch == 1
    # Advance past max_wait; without the drain the watchdog would tip here.
    mono[0] = 2.0
    assert s.tick() is False
    assert s.epoch == 1


async def test_event_burst_sets_interrupt_flag():
    s = AgentState(bucket=ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0))
    assert not s.interrupt.is_set()
    # 30 ACTIVITY events × 0.1 score = 3.0 → tips once.
    for _ in range(30):
        s.push(mk(Kind.ACTIVITY))
    assert s.interrupt.is_set()


def test_tick_fires_max_wait_watchdog(monkeypatch):
    """With leak disabled and a small max_wait, a single drip followed
    by a late tick triggers the watchdog."""
    import tmuxllm.state as state_mod

    mono = [0.0]
    monkeypatch.setattr(state_mod.time, "monotonic", lambda: mono[0])

    s = AgentState(bucket=ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=1.0))
    mono[0] = 0.0
    s.push(mk(Kind.ACTIVITY))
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


# --- Bucket-as-content-carrier (Task 4) lifecycle tests ---


def test_push_high_kinds_no_longer_bypass_bucket():
    """Single CMD_CHANGE (score 1.5) does NOT tip a default bucket
    (capacity 10). Confirms the structural HIGH bypass is gone — the
    only path to a tip is bucket accumulation or priority bypass."""
    s = AgentState()
    s.push(mk(Kind.CMD_CHANGE))
    assert s.epoch == 0
    assert s.last_release is None


def test_push_priority_payload_force_releases_bucket():
    """Priority events drain accumulated drips PLUS themselves into one
    BucketRelease with cause='priority'. Verifies the force_release path
    integrates correctly with State."""
    s = AgentState()
    s.push(mk(Kind.CMD_CHANGE))
    s.push(mk(Kind.TOOL_STARTED))
    # Now a priority pattern fires.
    s.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PATTERN_MATCH, payload={"priority": True}))
    assert s.epoch == 1
    assert isinstance(s.last_release, BucketRelease)
    assert s.last_release.cause == "priority"
    # Three drips ride out: cmd_change, tool_started, pattern_match.
    assert [d.kind for d in s.last_release.drips] == [
        "cmd_change",
        "tool_started",
        "pattern_match",
    ]


def test_push_pane_dead_routes_through_bucket_with_priority_path():
    """PANE_DEAD must wake the reasoner immediately (terminal signal,
    can't wait on max_wait). Routes via the priority path; the sticky
    flag is set independently of the release."""
    s = AgentState()
    s.push(Event(ts=0, tier=Tier.LOW, kind=Kind.PANE_DEAD, payload={}))
    assert s.pane_dead is True
    assert s.epoch == 1
    assert s.last_release is not None
    assert s.last_release.cause == "priority"


def test_consume_release_returns_and_clears():
    """consume_release returns the stored release and clears it. One-shot
    semantics — the release rides in exactly one payload."""
    s = _small_state()
    s.push(mk(Kind.PROMPT_READY))  # tips small bucket
    rel = s.consume_release()
    assert isinstance(rel, BucketRelease)
    assert s.last_release is None


def test_consume_release_returns_none_after_consumption():
    """Second call to consume_release without an intervening tip returns
    None — successive payloads after one tip don't see the same release
    repeated."""
    s = _small_state()
    s.push(mk(Kind.PROMPT_READY))
    s.consume_release()
    assert s.consume_release() is None


def test_consume_release_returns_none_when_no_tip_yet():
    """Initial state — never tipped — also returns None."""
    s = AgentState()
    assert s.consume_release() is None


def test_two_tips_in_a_row_each_consumed_separately():
    """Tip → consume → tip → consume produces two distinct releases
    with the second's drips not bleeding into the first."""
    s = _small_state()
    s.push(mk(Kind.PROMPT_READY, ts=1.0))
    rel1 = s.consume_release()
    s.push(mk(Kind.PROMPT_READY, ts=2.0))
    rel2 = s.consume_release()
    assert rel1 is not None and rel2 is not None
    assert rel1 is not rel2
    assert [d.ts for d in rel1.drips] == [1.0]
    assert [d.ts for d in rel2.drips] == [2.0]


def test_two_tips_without_consume_overwrite():
    """If two tips happen before consume_release, the second overwrites
    the first. Asyncio is single-threaded so this only happens within
    one scheduling window — documented behaviour, not a bug."""
    s = _small_state()
    s.push(mk(Kind.PROMPT_READY, ts=1.0))
    s.push(mk(Kind.PROMPT_READY, ts=2.0))
    rel = s.consume_release()
    assert rel is not None
    # The second tip's release is what's stored.
    assert [d.ts for d in rel.drips] == [2.0]


def test_on_release_observer_fires_on_each_tip():
    """Observer (used by SessionLogger in Task 6) fires for each tip,
    not for non-tipping pushes. Errors are swallowed."""
    seen: list = []

    def boom_then_record(rel):
        # First call raises, subsequent calls record. Verifies that an
        # observer exception doesn't break the loop.
        if not seen:
            seen.append("first-raised")
            raise RuntimeError("observer broke")
        seen.append(rel.cause)

    s = AgentState(
        bucket=ShishiOdoshiBucket(capacity=2.0, leak_rate=0.0, max_wait_s=1e9),
        on_release=boom_then_record,
    )
    # Two tips: first raises (swallowed), second records.
    s.push(mk(Kind.PROMPT_READY, ts=1.0))
    s.push(mk(Kind.PROMPT_READY, ts=2.0))
    assert seen == ["first-raised", "capacity"]
