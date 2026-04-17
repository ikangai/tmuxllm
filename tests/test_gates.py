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
