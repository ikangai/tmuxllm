from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .state import AgentState


async def wait_for_settling(
    interrupt: asyncio.Event,
    window_s: float,
    *,
    priority: asyncio.Event | None = None,
) -> None:
    """Block until `interrupt` has stayed cleared for `window_s` seconds, OR
    until `priority` is set (if provided).

    Each iteration clears `interrupt` and waits up to `window_s`. If the flag
    fires within the window, the wait restarts from zero.

    The priority bypass exists for time-sensitive signals like `sudo`'s
    Password: echo window (design §8). `sudo`'s default echo timeout is a
    few seconds — shorter than settling + LLM-call + dispatch, which would
    otherwise miss the prompt. Any priority flag (set at entry or raised
    during the wait) returns immediately with both flags cleared.
    """
    if window_s < 0:
        raise ValueError(f"window_s must be >= 0, got {window_s}")

    if priority is not None and priority.is_set():
        # Entry bypass. If another push() sets `priority` between these two
        # clear() calls, that signal rides on the interrupt flag set by the
        # same push and will be picked up on the next reason_loop iteration's
        # gate entry — a one-cycle latency, not a lost wake-up.
        priority.clear()
        interrupt.clear()
        return

    while True:
        interrupt.clear()
        if priority is None:
            try:
                await asyncio.wait_for(interrupt.wait(), timeout=window_s)
            except TimeoutError:
                return
            continue

        # With priority: race interrupt.wait() and priority.wait(). The first
        # to fire (or the timeout) decides the branch.
        interrupt_task = asyncio.create_task(interrupt.wait())
        priority_task = asyncio.create_task(priority.wait())
        try:
            done, pending = await asyncio.wait(
                [interrupt_task, priority_task],
                timeout=window_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (interrupt_task, priority_task):
                if not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t

        if priority.is_set():
            priority.clear()
            interrupt.clear()
            return
        if not done:
            # Timeout — quiet window passed with no events.
            return
        # Interrupt fired → loop restarts settling (normal semantics).


async def wait_for_release(state: AgentState) -> None:
    """Block until `state.last_release` is non-None OR `state.priority` fires.

    Replaces wait_for_settling's role in the new wake-gate design (see
    `docs/plans/2026-04-29-bucket-as-wake-gate.md`). Unlike settling,
    this never times out — indefinite waiting is the point. The bucket's
    `max_wait_s` watchdog provides the maximum-sleep floor by tipping
    on its own when accumulated weight has held for that long.

    Two return paths:
      - **Release path**: `last_release` is non-None. Returned without
        consuming the release — `build_rich_payload` calls
        `consume_release()` to read and clear it.
      - **Priority path**: `state.priority` is set. The flag (and
        `state.interrupt`) are cleared on return so the next iteration
        starts fresh. Preserves the sudo / `[y/N]` bypass that
        wait_for_settling provided.

    Both paths clear `state.priority` and `state.interrupt` if set —
    they're internal wake signals consumed by this gate; the LLM-facing
    priority signal lives in `release.cause="priority"` which is set by
    `force_release` and rides in the payload.

    Defensive: if `state.interrupt` fires without a release being set
    (e.g., a future caller signals interrupt without going through
    `_tip`), the gate keeps waiting rather than returning empty-handed.
    """
    # Entry: release already pending from the previous tick. Priority
    # (if also set from the same tip) gets consumed alongside.
    if state.last_release is not None:
        state.priority.clear()
        state.interrupt.clear()
        return
    # Entry: priority bypass — no release yet but signal is time-sensitive.
    if state.priority.is_set():
        state.priority.clear()
        state.interrupt.clear()
        return

    while True:
        # Clear the interrupt flag so we wake on the *next* firing,
        # not a stale set from a previous cycle. The actual wake-up is
        # the race below; we just need to be ready to observe it.
        state.interrupt.clear()
        interrupt_task = asyncio.create_task(state.interrupt.wait())
        priority_task = asyncio.create_task(state.priority.wait())
        try:
            await asyncio.wait(
                [interrupt_task, priority_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for t in (interrupt_task, priority_task):
                if not t.done():
                    t.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await t

        # Release path takes precedence — clear priority too if it
        # also set (consistent with the entry-path semantics).
        if state.last_release is not None:
            state.priority.clear()
            state.interrupt.clear()
            return
        # Priority-only path — no release, but priority signals wake.
        if state.priority.is_set():
            state.priority.clear()
            state.interrupt.clear()
            return
        # Interrupt fired without a release and without priority —
        # malformed signal from a non-_tip caller. Keep waiting.
