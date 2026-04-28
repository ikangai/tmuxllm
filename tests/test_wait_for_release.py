"""Tests for wait_for_release — the new wake gate that lets the bucket
actually control reasoner call frequency.

Replaces wait_for_settling's role in reason_loop. Unlike wait_for_settling
(which returns on `window_s` of silence regardless), this blocks until
state.last_release is non-None OR state.priority fires. No timeout.
"""

from __future__ import annotations

import asyncio

import pytest

from tmuxllm.bucket import BucketRelease, Drip
from tmuxllm.gates import wait_for_release
from tmuxllm.state import AgentState


def _release(cause: str = "capacity", n_drips: int = 1) -> BucketRelease:
    """Build a BucketRelease with sensible defaults so test bodies stay
    focused on gate semantics, not data-shape construction."""
    drips = tuple(
        Drip(ts=float(i), score=1.0, kind="cmd_change", payload={}) for i in range(n_drips)
    )
    return BucketRelease(cause=cause, drips=drips, total_weight=float(n_drips))


async def test_wait_for_release_returns_immediately_when_release_exists():
    """If state.last_release is already non-None at entry, the function
    returns without blocking. This handles the case where a tip happened
    between the previous reason_loop iteration and the next call to
    wait_for_release — the release is waiting; consume it on the next
    payload build."""
    state = AgentState()
    state.last_release = _release()
    # Should return without timing out — wrap in wait_for to enforce.
    await asyncio.wait_for(wait_for_release(state), timeout=0.5)
    # Release stays — wait_for_release does NOT consume it; the payload
    # builder does that via consume_release().
    assert state.last_release is not None


async def test_wait_for_release_blocks_until_release_lands():
    """Without a release at entry, the function blocks. Push an event
    that tips a small bucket; the function returns. Verifies the
    interrupt-driven wakeup path."""
    from tmuxllm.events import Event, Kind, Tier
    from tmuxllm.state import ShishiOdoshiBucket

    # Small bucket so a single push tips it.
    state = AgentState(bucket=ShishiOdoshiBucket(capacity=0.5, leak_rate=0.0))
    assert state.last_release is None

    async def push_after_delay() -> None:
        await asyncio.sleep(0.05)
        state.push(Event(ts=0.0, tier=Tier.LOW, kind=Kind.PROMPT_READY, payload={}))

    # The wait should resolve once the push tips the bucket.
    async with asyncio.TaskGroup() as tg:
        tg.create_task(push_after_delay())
        tg.create_task(asyncio.wait_for(wait_for_release(state), timeout=1.0))

    assert state.last_release is not None
    assert state.last_release.cause == "capacity"


async def test_wait_for_release_returns_on_priority_set_at_entry():
    """Priority bypass at entry — preserves the sudo / [y/N] semantics
    from wait_for_settling. Priority flag is cleared on return."""
    state = AgentState()
    state.priority.set()
    assert state.last_release is None  # no release; priority is the only signal
    await asyncio.wait_for(wait_for_release(state), timeout=0.5)
    # Priority cleared so the next iteration doesn't double-fire on it.
    assert not state.priority.is_set()


async def test_wait_for_release_returns_on_priority_set_during_wait():
    """Mid-wait priority signal also wakes the gate. This is the case
    where a sudo prompt fires while the reasoner is sleeping for a long
    silent command."""
    state = AgentState()
    assert state.last_release is None

    async def set_priority_after_delay() -> None:
        await asyncio.sleep(0.05)
        state.priority.set()
        # Also set interrupt — push() does this via _tip; but a bare
        # priority signal might not. Defensive: gate must wake on
        # priority alone.
        state.interrupt.set()

    async with asyncio.TaskGroup() as tg:
        tg.create_task(set_priority_after_delay())
        tg.create_task(asyncio.wait_for(wait_for_release(state), timeout=1.0))

    assert not state.priority.is_set()


async def test_wait_for_release_does_not_consume_release():
    """Returning from wait_for_release leaves the release in
    state.last_release — the payload builder consumes it via
    consume_release(). Two layers of state separation: gate decides
    when to wake, payload decides what to send."""
    state = AgentState()
    rel = _release()
    state.last_release = rel
    await asyncio.wait_for(wait_for_release(state), timeout=0.5)
    # Untouched.
    assert state.last_release is rel


async def test_wait_for_release_clears_priority_on_either_return_path():
    """Under the wake-gate design, the priority flag is purely an internal
    wake signal — its only consumer was wait_for_settling. wait_for_release
    clears it on every return so it never stays set across cycles and
    can't double-fire the next iteration. The LLM-facing priority signal
    is `release.cause="priority"` (from force_release), which carries
    its own non-clearing payload."""
    state = AgentState()
    state.last_release = _release()
    state.priority.set()
    await asyncio.wait_for(wait_for_release(state), timeout=0.5)
    # Single source of truth: release.cause carries the priority signal
    # for the LLM; the in-loop flag is consumed.
    assert not state.priority.is_set()


async def test_wait_for_release_handles_interrupt_without_release():
    """Defensive: if the interrupt fires without state.last_release being
    set (legacy code path or test stub), the gate keeps waiting rather
    than returning with no release. Guards against the bug class where
    a future caller signals interrupt without going through _tip."""
    state = AgentState()
    state.interrupt.set()  # interrupt set, but no release
    # The gate should NOT return — wait_for must time out.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(wait_for_release(state), timeout=0.2)
