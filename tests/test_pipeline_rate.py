"""Pipeline rate-limiting unit tests — no tmux required.

Directly exercises PipelineRunner._ingest_hook to verify that sustained
high-rate ACTIVITY hook traffic classifies as NOISE (dropped before the
bucket) while sub-threshold rates still drip into the bucket.
"""

from tmuxllm.events import Kind
from tmuxllm.pipeline import PipelineRunner
from tmuxllm.state import AgentState, ShishiOdoshiBucket
from tmuxllm.tmux import TmuxClient


def _make_runner() -> PipelineRunner:
    return PipelineRunner(
        tmux=TmuxClient(socket="unused"),
        pane="%0",
        state=AgentState(bucket=ShishiOdoshiBucket(capacity=5.0, leak_rate=0.0)),
        socket_path="/tmp/unused.sock",
    )


def _prime_tracker(runner: PipelineRunner, pane: str, count: int) -> None:
    """Put `count` recent timestamps into the rate tracker so the next call
    sees a pre-existing high rate — simulates a pane that was already busy."""
    import time as _time

    now = _time.monotonic()
    for i in range(count):
        runner._rate_tracker.record(pane, now - 0.001 * i)


def test_post_flood_activity_is_classified_as_noise():
    """Once rate_hz exceeds 10, further activity is dropped as NOISE —
    it should not drip into the bucket and not land in the event log."""
    r = _make_runner()
    _prime_tracker(r, "%0", 15)  # pre-existing high rate
    assert r.state.epoch == 0
    for _ in range(20):
        r._ingest_hook((Kind.ACTIVITY, "%0"))
    # All 20 were NOISE → zero epoch bumps, nothing logged.
    assert r.state.epoch == 0
    assert not any(ev.kind is Kind.ACTIVITY for ev in r.state.recent_events())


def test_moderate_rate_activity_still_drips_into_bucket():
    """Sub-10Hz activity must continue to reach the bucket as LOW.

    Five ACTIVITY events into capacity=5 must tip the bucket exactly once.
    """
    r = _make_runner()
    for _ in range(5):
        r._ingest_hook((Kind.ACTIVITY, "%0"))
    # 5 events within microseconds computes rate_hz=1..5 — all under the
    # 10 Hz NOISE threshold, all LOW, bucket tips exactly once at the 5th.
    assert r.state.epoch == 1


def test_silence_and_bell_unaffected_by_rate_tracking():
    """Non-ACTIVITY hook kinds must still wake the reasoner (HIGH tier)."""
    r = _make_runner()
    r._ingest_hook((Kind.SILENCE, "%0"))
    assert r.state.epoch == 1
    r._ingest_hook((Kind.BELL, "%0"))
    assert r.state.epoch == 2


def test_rate_tracker_scoped_per_pane():
    """Flooding pane %0 must not cause pane %1's activity to be mis-classified."""
    r = _make_runner()
    _prime_tracker(r, "%0", 15)
    for _ in range(20):
        r._ingest_hook((Kind.ACTIVITY, "%0"))  # all NOISE
    epoch_after_flood = r.state.epoch
    # %1 has seen nothing; one event there should be LOW (rate_hz=1).
    r._ingest_hook((Kind.ACTIVITY, "%1"))
    # cap=5 so one drip doesn't tip, but the event must be logged.
    assert r.state.epoch == epoch_after_flood
    logged_panes_activities = [ev for ev in r.state.recent_events() if ev.kind is Kind.ACTIVITY]
    assert len(logged_panes_activities) == 1
