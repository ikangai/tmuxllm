from tmuxllm.sensor import ActivityRateTracker


def test_empty_tracker_reports_zero_rate():
    t = ActivityRateTracker(window_s=1.0)
    assert t.rate_hz("%0", now_mono=0.0) == 0


def test_single_event_reports_rate_one():
    t = ActivityRateTracker(window_s=1.0)
    t.record("%0", now_mono=0.0)
    assert t.rate_hz("%0", now_mono=0.0) == 1


def test_twelve_events_in_one_second_reports_twelve():
    t = ActivityRateTracker(window_s=1.0)
    for i in range(12):
        t.record("%0", now_mono=i * 0.05)  # 20Hz for 0.55s → 12 events
    # Query at the last recorded time: all 12 fall within the 1s window.
    assert t.rate_hz("%0", now_mono=0.55) == 12


def test_events_older_than_window_evicted():
    t = ActivityRateTracker(window_s=1.0)
    # 5 events at t=0..0.4, one at t=2.0, query at t=2.1 → only the late one counts.
    for i in range(5):
        t.record("%0", now_mono=i * 0.1)
    t.record("%0", now_mono=2.0)
    assert t.rate_hz("%0", now_mono=2.1) == 1


def test_distinct_panes_isolated():
    t = ActivityRateTracker(window_s=1.0)
    for i in range(10):
        t.record("%0", now_mono=i * 0.05)
    t.record("%1", now_mono=0.4)
    assert t.rate_hz("%0", now_mono=0.5) == 10
    assert t.rate_hz("%1", now_mono=0.5) == 1


def test_rate_returned_as_int():
    """Classifier reads payload['rate_hz'] with default 0; keep the same type."""
    t = ActivityRateTracker(window_s=1.0)
    t.record("%0", now_mono=0.0)
    assert isinstance(t.rate_hz("%0", now_mono=0.0), int)
