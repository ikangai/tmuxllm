from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field

from .events import Event, Tier


@dataclass
class AgentState:
    max_events: int = 128
    rolling_summary: str = ""
    _log: deque[Event] = field(default_factory=deque)
    epoch: int = 0
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)

    def push(self, ev: Event) -> None:
        if ev.tier is Tier.NOISE:
            return
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append(ev)
        if ev.tier is Tier.HIGH:
            self.epoch += 1
            self.interrupt.set()

    def recent_events(self) -> list[Event]:
        return list(self._log)

    def evict_older_than(self, max_age_s: float, now: float) -> Iterable[Event]:
        evicted: list[Event] = []
        while self._log and (now - self._log[0].ts) > max_age_s:
            evicted.append(self._log.popleft())
        return evicted
