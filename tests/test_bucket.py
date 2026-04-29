"""Tests for ShishiOdoshiBucket — leaky-bucket accumulator that now carries
Drips and emits BucketRelease on tip (instead of returning bool).

Existing 9 tests preserved (signatures updated for the new return type +
Drip-instead-of-float input). 8 new tests cover the carry-content
behaviour: drips are recorded, releases include them in arrival order,
the tip cause is correctly attributed, force_release drains everything
including the triggering drip.
"""

from tmuxllm.bucket import BucketRelease, Drip
from tmuxllm.state import ShishiOdoshiBucket


def _d(score: float, kind: str = "cmd_change", ts: float = 0.0) -> Drip:
    """Test helper — minimal Drip with sensible defaults so test bodies
    stay focused on bucket mechanics, not Drip construction noise."""
    return Drip(ts=ts, score=score, kind=kind, payload={})


# --- Existing 9 tests, updated for the new API ---


def test_fresh_bucket_reports_no_tip_on_first_drip_below_capacity():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=0.0, max_wait_s=1e9)
    assert b.drip(_d(1.0), now_mono=0.0) is None


def test_drips_summing_to_capacity_tip():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=0.0, max_wait_s=1e9)
    results = [b.drip(_d(1.0), now_mono=0.0) for _ in range(10)]
    assert all(r is None for r in results[:-1])
    assert isinstance(results[-1], BucketRelease)


def test_tip_drains_bucket_to_zero():
    b = ShishiOdoshiBucket(capacity=5.0, leak_rate=0.0, max_wait_s=1e9)
    for _ in range(5):
        b.drip(_d(1.0), now_mono=0.0)  # 5th drip tips
    # Post-drain: next 4 drips stay below capacity (no tip).
    for _ in range(4):
        assert b.drip(_d(1.0), now_mono=0.0) is None
    # 5th post-drain drip refills to capacity and tips again.
    assert isinstance(b.drip(_d(1.0), now_mono=0.0), BucketRelease)


def test_leak_drains_level_linearly_over_time():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    b.drip(_d(5.0), now_mono=0.0)
    # 4s later: level drained 5 - 4*1 = 1; +1 drip = 2, well below cap.
    assert b.drip(_d(1.0), now_mono=4.0) is None
    # 10s further idle fully drains the bucket — but first_nonempty stays
    # set (sticky-watchdog semantics), so this drip rides in the same
    # accumulation window. max_wait_s=1e9 so the watchdog can't fire here.
    assert b.drip(_d(1.0), now_mono=14.0) is None
    # Big drip tips immediately.
    assert isinstance(b.drip(_d(20.0), now_mono=14.0), BucketRelease)


def test_sustained_below_leak_rate_never_tips():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    # 0.5 weight/s when leak is 1.0/s → net -0.5/s → level pinned near zero.
    for t in range(30):
        assert b.drip(_d(0.5), now_mono=float(t)) is None


def test_max_wait_watchdog_tips_via_poll_with_no_further_drips():
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    b.drip(_d(1.0), now_mono=0.0)  # well below cap
    assert b.poll(now_mono=3.0) is None
    rel = b.poll(now_mono=5.0)
    assert isinstance(rel, BucketRelease)
    assert rel.cause == "max_wait"


def test_max_wait_watchdog_does_not_tip_when_bucket_empty():
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    assert b.poll(now_mono=10.0) is None
    assert b.poll(now_mono=1000.0) is None


def test_poll_before_any_drip_is_noop():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=5.0)
    assert b.poll(now_mono=0.0) is None
    assert b.poll(now_mono=100.0) is None


def test_leak_never_goes_negative():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    b.drip(_d(2.0), now_mono=0.0)
    # Long idle drains to zero, not below.
    assert b.poll(now_mono=1000.0) is None
    # Adding capacity worth of weight still tips (no negative offset carried).
    assert isinstance(b.drip(_d(10.0), now_mono=1000.0), BucketRelease)


# --- New tests for the carry-content behaviour ---


def test_drip_records_event_and_score():
    """Drips accumulate inside the bucket — visible only on tip via the
    BucketRelease's drips tuple. Single-drip-tip scenario for clarity."""
    b = ShishiOdoshiBucket(capacity=2.0, leak_rate=0.0, max_wait_s=1e9)
    rel = b.drip(_d(2.0, kind="prompt_ready", ts=1.5), now_mono=0.0)
    assert isinstance(rel, BucketRelease)
    assert len(rel.drips) == 1
    assert rel.drips[0].score == 2.0
    assert rel.drips[0].kind == "prompt_ready"
    assert rel.drips[0].ts == 1.5


def test_tip_returns_release_with_all_drips_since_last_tip():
    """All drips that contributed to the tip ride in the release, in
    arrival order. The reasoner reads top-to-bottom as a timeline."""
    b = ShishiOdoshiBucket(capacity=5.0, leak_rate=0.0, max_wait_s=1e9)
    b.drip(_d(1.5, kind="cmd_change", ts=1.0), now_mono=1.0)
    b.drip(_d(0.5, kind="tool_started", ts=2.0), now_mono=2.0)
    b.drip(_d(2.0, kind="prompt_ready", ts=3.0), now_mono=3.0)
    rel = b.drip(_d(1.5, kind="cmd_change", ts=4.0), now_mono=4.0)
    assert isinstance(rel, BucketRelease)
    assert len(rel.drips) == 4
    assert [d.kind for d in rel.drips] == [
        "cmd_change",
        "tool_started",
        "prompt_ready",
        "cmd_change",
    ]
    assert rel.total_weight == 5.5  # 1.5+0.5+2.0+1.5


def test_tip_release_cause_capacity_when_level_reaches_capacity():
    """Capacity-triggered tip is labelled `cause='capacity'`. The reasoner
    can branch on this — different cause = different reason to wake."""
    b = ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0, max_wait_s=1e9)
    b.drip(_d(1.0), now_mono=0.0)
    rel = b.drip(_d(2.0), now_mono=0.0)
    assert rel is not None
    assert rel.cause == "capacity"


def test_tip_release_cause_max_wait_when_watchdog_fires():
    """Watchdog-triggered tip is labelled `cause='max_wait'`. Distinguishes
    `bucket filled up with real signal` from `bucket sat on a small
    accumulation past the patience threshold`."""
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    b.drip(_d(1.0), now_mono=0.0)
    rel = b.poll(now_mono=5.0)
    assert rel is not None
    assert rel.cause == "max_wait"


def test_force_release_drains_drips_with_cause_priority():
    """force_release accepts a triggering drip and emits a release that
    contains both the previously-accumulated drips AND the new one. The
    cause is `priority` so the LLM knows this was a time-sensitive
    bypass, not a natural fill."""
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=1e9)
    b.drip(_d(1.0, kind="cmd_change"), now_mono=0.0)
    b.drip(_d(0.5, kind="tool_started"), now_mono=0.5)
    rel = b.force_release(_d(10.0, kind="pattern_match"), now_mono=1.0)
    assert rel.cause == "priority"
    assert len(rel.drips) == 3
    assert rel.drips[-1].kind == "pattern_match"
    # After force_release, bucket is drained — next drip starts fresh.
    assert b.drip(_d(0.5), now_mono=2.0) is None


def test_drain_clears_drips_to_empty():
    """Internal drain (used after every tip) clears the drips list so
    the next accumulation period starts fresh. Verified through the
    public API — after a tip, the next non-tipping drip should produce
    a release with only one drip when it eventually tips."""
    b = ShishiOdoshiBucket(capacity=2.0, leak_rate=0.0, max_wait_s=1e9)
    b.drip(_d(2.0, kind="alt_screen_change"), now_mono=0.0)  # tips immediately
    rel = b.drip(_d(2.0, kind="alt_screen_change"), now_mono=1.0)  # tips again
    assert rel is not None
    assert len(rel.drips) == 1, "drips list must be cleared between tips"


def test_consecutive_tips_do_not_carry_drips_across():
    """Belt-and-braces: explicit two-tip sequence shows drips are
    cycle-scoped, not session-scoped."""
    b = ShishiOdoshiBucket(capacity=3.0, leak_rate=0.0, max_wait_s=1e9)
    b.drip(_d(1.0, kind="cmd_change"), now_mono=0.0)
    b.drip(_d(1.0, kind="cmd_change"), now_mono=0.0)
    rel1 = b.drip(_d(1.0, kind="prompt_ready"), now_mono=0.0)
    assert rel1 is not None
    assert [d.kind for d in rel1.drips] == ["cmd_change", "cmd_change", "prompt_ready"]

    b.drip(_d(1.5, kind="cmd_change"), now_mono=1.0)
    rel2 = b.drip(_d(1.5, kind="prompt_ready"), now_mono=1.0)
    assert rel2 is not None
    assert [d.kind for d in rel2.drips] == ["cmd_change", "prompt_ready"]


def test_drips_in_release_preserve_arrival_order():
    """Order is the load-bearing property — the reasoner reads the trace
    top-to-bottom expecting causality to flow forward in time."""
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=2.0)
    # Drip 5 events with distinct kinds; force-release picks them up
    # in the order they landed.
    kinds = ["cmd_change", "tool_started", "activity", "prompt_ready", "cmd_change"]
    for i, k in enumerate(kinds):
        b.drip(_d(0.1, kind=k, ts=float(i)), now_mono=float(i) * 0.1)
    rel = b.force_release(_d(0.0, kind="pattern_match"), now_mono=1.0)
    arrived_kinds = [d.kind for d in rel.drips[:-1]]  # last one is the trigger
    assert arrived_kinds == kinds


# --- Sticky watchdog: drips outlive level-decay-to-zero until a release ---
#
# Closes the escape-hatch gap: with leak_rate>0, a sub-capacity burst that
# drains before max_wait_s used to leave the bucket *empty* (level=0,
# first_nonempty=None, drips=[]) — at which point _check_tip's `level>0`
# guard prevented the watchdog from firing forever. Single small commands
# and slow trickles produced no LLM wake-up. The fix scopes the watchdog
# clock and the drip list to "since last release", not "since level was
# non-zero". Capacity tipping still uses level (untouched).


def test_max_wait_fires_after_burst_fully_leaks():
    """Single 5-weight burst with leak_rate=1.0 drains in 5s; watchdog at
    max_wait_s=10s must still fire even though the level decayed to zero
    halfway through. Pre-fix: bucket forgot the drip and never tipped."""
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=10.0)
    b.drip(_d(5.0, kind="cmd_change", ts=0.0), now_mono=0.0)
    # Mid-window: level fully drained, but the watchdog clock keeps running.
    assert b.poll(now_mono=6.0) is None
    # max_wait elapsed since first drip — fire.
    rel = b.poll(now_mono=10.0)
    assert isinstance(rel, BucketRelease)
    assert rel.cause == "max_wait"
    assert len(rel.drips) == 1
    assert rel.drips[0].score == 5.0


def test_slow_trickle_below_leak_rate_tips_on_max_wait():
    """Sustained sub-leak drips never sum above the leak; the level pins
    near zero. Pre-fix: each drip into a level-0 bucket reset
    first_nonempty to *now*, so the watchdog clock kept restarting and
    max_wait was unreachable. Post-fix: first_nonempty is sticky until
    drain, so the watchdog reflects "any activity in this window"."""
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=5.0)
    # Drips at t=0, 2, 4 — each fully leaks before the next arrives,
    # so the level is zero at every observation point. None of these
    # drips on their own crosses max_wait (4-0=4 < 5).
    for t_s in (0.0, 2.0, 4.0):
        assert b.drip(_d(0.1, kind="activity", ts=t_s), now_mono=t_s) is None
    # Poll past max_wait_s after the FIRST drip. With sticky first_nonempty,
    # the watchdog fires even though the level is currently zero.
    rel = b.poll(now_mono=5.0)
    assert isinstance(rel, BucketRelease)
    assert rel.cause == "max_wait"
    # All three drips ride out — the LLM sees the full trajectory of the
    # window, not just whichever drip happened to be holding level above
    # zero at the moment of poll.
    assert len(rel.drips) == 3


def test_drips_persist_across_leak_to_zero_until_release():
    """Drip list scope is "since last drain", not "since level>0".
    Verifies the public consequence: a release after a leak-to-zero
    period contains drips from before the leak window."""
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    b.drip(_d(2.0, kind="cmd_change", ts=0.0), now_mono=0.0)
    # Confirm the level decayed to zero by t=3 (leak removes 3.0 from 2.0
    # → clamped at 0); the drip must NOT be forgotten.
    assert b.poll(now_mono=3.0) is None
    # Big drip later tips on capacity. The release carries both drips.
    rel = b.drip(_d(10.0, kind="alt_screen_change", ts=3.0), now_mono=3.0)
    assert isinstance(rel, BucketRelease)
    assert [d.kind for d in rel.drips] == ["cmd_change", "alt_screen_change"]


def test_release_clears_first_nonempty_so_next_window_is_fresh():
    """Drain (post-release) is the only reset point. After a max_wait
    fire, the watchdog clock restarts only when the next drip lands —
    not immediately. Without this, two consecutive max_wait fires could
    happen back-to-back without any new activity."""
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    b.drip(_d(1.0, kind="cmd_change", ts=0.0), now_mono=0.0)
    rel = b.poll(now_mono=5.0)
    assert rel is not None and rel.cause == "max_wait"
    # No new drips, no further releases. first_nonempty was cleared by
    # _drain; the watchdog has nothing to time.
    assert b.poll(now_mono=10.0) is None
    assert b.poll(now_mono=100.0) is None
    # New drip starts a fresh window.
    b.drip(_d(1.0, kind="cmd_change", ts=100.0), now_mono=100.0)
    assert b.poll(now_mono=104.0) is None
    rel2 = b.poll(now_mono=105.0)
    assert rel2 is not None and rel2.cause == "max_wait"
