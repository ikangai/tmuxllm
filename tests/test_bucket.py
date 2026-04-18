from tmuxllm.state import ShishiOdoshiBucket


def test_fresh_bucket_reports_no_tip_on_first_drip_below_capacity():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=0.0, max_wait_s=1e9)
    assert b.drip(1.0, now_mono=0.0) is False


def test_drips_summing_to_capacity_tip():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=0.0, max_wait_s=1e9)
    results = [b.drip(1.0, now_mono=0.0) for _ in range(10)]
    assert results[:-1] == [False] * 9
    assert results[-1] is True


def test_tip_drains_bucket_to_zero():
    b = ShishiOdoshiBucket(capacity=5.0, leak_rate=0.0, max_wait_s=1e9)
    for _ in range(5):
        b.drip(1.0, now_mono=0.0)  # 5th drip tips
    # Post-drain: next 4 drips stay below capacity (no tip).
    for _ in range(4):
        assert b.drip(1.0, now_mono=0.0) is False
    # 5th post-drain drip refills to capacity and tips again.
    assert b.drip(1.0, now_mono=0.0) is True


def test_leak_drains_level_linearly_over_time():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    b.drip(5.0, now_mono=0.0)
    # 4s later: level drained 5 - 4*1 = 1; +1 drip = 2, well below cap.
    assert b.drip(1.0, now_mono=4.0) is False
    # 10s further idle fully drains the bucket; one drip resets first-nonempty.
    assert b.drip(1.0, now_mono=14.0) is False
    # Big drip tips immediately.
    assert b.drip(20.0, now_mono=14.0) is True


def test_sustained_below_leak_rate_never_tips():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    # 0.5 weight/s when leak is 1.0/s → net -0.5/s → level pinned near zero.
    for t in range(30):
        assert b.drip(0.5, now_mono=float(t)) is False


def test_max_wait_watchdog_tips_via_poll_with_no_further_drips():
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    b.drip(1.0, now_mono=0.0)  # well below cap
    assert b.poll(now_mono=3.0) is False
    assert b.poll(now_mono=5.0) is True


def test_max_wait_watchdog_does_not_tip_when_bucket_empty():
    b = ShishiOdoshiBucket(capacity=100.0, leak_rate=0.0, max_wait_s=5.0)
    assert b.poll(now_mono=10.0) is False
    assert b.poll(now_mono=1000.0) is False


def test_poll_before_any_drip_is_noop():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=5.0)
    assert b.poll(now_mono=0.0) is False
    assert b.poll(now_mono=100.0) is False


def test_leak_never_goes_negative():
    b = ShishiOdoshiBucket(capacity=10.0, leak_rate=1.0, max_wait_s=1e9)
    b.drip(2.0, now_mono=0.0)
    # Long idle drains to zero, not below.
    assert b.poll(now_mono=1000.0) is False
    # Adding capacity worth of weight still tips (no negative offset carried).
    assert b.drip(10.0, now_mono=1000.0) is True
