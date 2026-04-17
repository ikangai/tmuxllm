from __future__ import annotations

import asyncio


async def wait_for_settling(interrupt: asyncio.Event, window_s: float) -> None:
    """Block until `interrupt` has stayed cleared for `window_s` seconds.

    Each call clears the flag and waits up to `window_s`. If the flag fires
    within that window, the wait restarts from zero. Returns with the flag
    in the cleared state.
    """
    if window_s < 0:
        raise ValueError(f"window_s must be >= 0, got {window_s}")
    while True:
        interrupt.clear()
        try:
            await asyncio.wait_for(interrupt.wait(), timeout=window_s)
        except TimeoutError:
            # Flag is already cleared by the loop-top clear; nothing set it
            # during this quiet window, so return straight away.
            return
