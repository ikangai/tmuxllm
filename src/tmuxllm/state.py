from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from .events import Event, Tier


@dataclass
class AgentState:
    max_events: int = 128
    rolling_summary: str = ""
    # Each entry is (monotonic_push_time, Event). push_mono is used for eviction
    # so wall-clock NTP corrections can't stall or flood the log.
    _log: deque[tuple[float, Event]] = field(default_factory=deque)
    epoch: int = 0
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)

    def push(self, ev: Event) -> None:
        if ev.tier is Tier.NOISE:
            return
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append((time.monotonic(), ev))
        if ev.tier is Tier.HIGH:
            self.epoch += 1
            self.interrupt.set()

    def recent_events(self) -> list[Event]:
        return [ev for _push_mono, ev in self._log]

    def evict_older_than(self, max_age_s: float) -> Iterable[Event]:
        """Evict events whose push-time is more than max_age_s ago (monotonic)."""
        evicted: list[Event] = []
        now_mono = time.monotonic()
        while self._log and (now_mono - self._log[0][0]) > max_age_s:
            evicted.append(self._log.popleft()[1])
        return evicted
