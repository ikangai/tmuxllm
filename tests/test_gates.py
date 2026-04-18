import asyncio

from tmuxllm.gates import wait_for_settling


async def test_settling_waits_quiet_period():
    interrupt = asyncio.Event()
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=0.1)
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= 0.1


async def test_settling_restarts_on_new_event():
    """A flip of the interrupt mid-wait must restart the settling window."""
    interrupt = asyncio.Event()

    async def bump():
        await asyncio.sleep(0.05)
        interrupt.set()

    start = asyncio.get_running_loop().time()
    bump_task = asyncio.create_task(bump())
    await wait_for_settling(interrupt, window_s=0.1)
    await bump_task
    elapsed = asyncio.get_running_loop().time() - start
    # bump fires at 0.05, then we wait another 0.1 → total >= 0.15.
    assert elapsed >= 0.15


async def test_settling_returns_immediately_if_already_clear_and_quiet():
    """With no events firing, settling completes in exactly one window."""
    interrupt = asyncio.Event()
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=0.05)
    elapsed = asyncio.get_running_loop().time() - start
    # Allow a tiny slack for scheduling; shouldn't take much more than one window.
    assert elapsed < 0.2


async def test_settling_handles_burst_of_events():
    """Rapid-fire events should keep resetting the window until they stop."""
    interrupt = asyncio.Event()

    async def burst():
        for _ in range(3):
            await asyncio.sleep(0.03)
            interrupt.set()

    start = asyncio.get_running_loop().time()
    burst_task = asyncio.create_task(burst())
    await wait_for_settling(interrupt, window_s=0.08)
    await burst_task
    elapsed = asyncio.get_running_loop().time() - start
    # Last event at 0.09, then wait another 0.08 → total >= 0.17.
    assert elapsed >= 0.15


async def test_settling_leaves_interrupt_cleared_on_return():
    """On return, the interrupt must be in the cleared state so the next
    reasoning cycle can detect fresh events."""
    interrupt = asyncio.Event()
    await wait_for_settling(interrupt, window_s=0.02)
    assert not interrupt.is_set()


async def test_settling_rejects_negative_window():
    import pytest

    interrupt = asyncio.Event()
    with pytest.raises(ValueError, match="window_s"):
        await wait_for_settling(interrupt, window_s=-0.1)


# --- Priority bypass (§8 fast-password-echo) ---


async def test_settling_priority_set_at_entry_returns_immediately():
    """`sudo` Password: echoes for only a few seconds. When a priority event is
    pending before the gate is entered, skip settling entirely."""
    interrupt = asyncio.Event()
    priority = asyncio.Event()
    priority.set()
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=1.0, priority=priority)
    elapsed = asyncio.get_running_loop().time() - start
    # No settling window burned — should return in microseconds.
    assert elapsed < 0.05, f"priority entry bypass should be instantaneous, got {elapsed}s"


async def test_settling_priority_fires_mid_wait_returns_immediately():
    """Priority can also arrive during the settling wait (LLM was mid-reason
    when the pattern matched). The gate must break out as soon as it fires."""
    interrupt = asyncio.Event()
    priority = asyncio.Event()

    async def bump_priority():
        await asyncio.sleep(0.03)
        priority.set()

    start = asyncio.get_running_loop().time()
    bump_task = asyncio.create_task(bump_priority())
    await wait_for_settling(interrupt, window_s=1.0, priority=priority)
    await bump_task
    elapsed = asyncio.get_running_loop().time() - start
    # Should return shortly after priority fires, not wait the full 1.0s window.
    assert elapsed < 0.2, f"priority mid-wait bypass took too long: {elapsed}s"


async def test_settling_priority_clears_both_flags_on_bypass():
    """After a priority-path return, both flags must be cleared so the next
    cycle can detect fresh events without false positives."""
    interrupt = asyncio.Event()
    priority = asyncio.Event()
    priority.set()
    interrupt.set()
    await wait_for_settling(interrupt, window_s=0.1, priority=priority)
    assert not interrupt.is_set()
    assert not priority.is_set()


async def test_settling_without_priority_arg_is_unchanged():
    """Existing callers that don't pass priority must get the old behaviour."""
    interrupt = asyncio.Event()
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=0.05)
    elapsed = asyncio.get_running_loop().time() - start
    # Exactly one window (plus scheduling slack).
    assert 0.04 <= elapsed < 0.2


async def test_settling_priority_wins_when_both_interrupt_and_priority_fire(monkeypatch):
    """Regression: if asyncio.wait puts BOTH tasks in `done` simultaneously
    (the scheduler can do this), the gate must still recognise the priority
    signal — not fall through to the interrupt branch and loop. Forces the
    race by swapping FIRST_COMPLETED for ALL_COMPLETED (the analogue of
    reasoner's `test_reason_once_cancellable_prefers_consume_when_both_done`).
    """
    import tmuxllm.gates as gates_mod

    interrupt = asyncio.Event()
    priority = asyncio.Event()

    async def bump_both():
        await asyncio.sleep(0.02)
        interrupt.set()
        priority.set()

    real_wait = asyncio.wait

    async def wait_all(tasks, **kwargs):
        # Keep the timeout but force both tasks to complete before returning.
        return await real_wait(tasks, return_when=asyncio.ALL_COMPLETED)

    monkeypatch.setattr(gates_mod.asyncio, "wait", wait_all)

    bump_task = asyncio.create_task(bump_both())
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=1.0, priority=priority)
    await bump_task
    elapsed = asyncio.get_running_loop().time() - start

    # Must exit via priority path (both flags cleared); must NOT loop again.
    assert not priority.is_set()
    assert not interrupt.is_set()
    assert elapsed < 0.3, f"both-fired race should short-circuit, got {elapsed}s"


async def test_settling_priority_unset_behaves_like_no_priority():
    """An unset priority Event must not cause spurious bypass — the gate still
    waits the full settling window."""
    interrupt = asyncio.Event()
    priority = asyncio.Event()  # not set
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=0.1, priority=priority)
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= 0.1
