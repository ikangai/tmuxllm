from __future__ import annotations

import asyncio
import contextlib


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
