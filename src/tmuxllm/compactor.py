from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass, field

from .events import Event, Kind
from .state import AgentState


def compact_spans(evicted: list[Event]) -> str:
    """Summarise evicted events as one line per CMD_CHANGE-delimited span."""
    if not evicted:
        return ""
    spans: list[list[Event]] = []
    current: list[Event] = []
    for e in evicted:
        if e.kind is Kind.CMD_CHANGE and current:
            spans.append(current)
            current = []
        current.append(e)
    if current:
        spans.append(current)

    lines: list[str] = []
    for span in spans:
        cmd = next((e.payload.get("to") for e in span if e.kind is Kind.CMD_CHANGE), "?")
        start = span[0].ts
        regex_hits: Counter[str] = Counter()
        for e in span:
            if e.kind is Kind.PATTERN_MATCH:
                regex_hits[e.payload.get("name", "?")] += e.payload.get("count", 1)
        hits_str = ", ".join(f"{k} x{v}" for k, v in regex_hits.items())
        bits = [f"T-{int(start)}s", f"cmd={cmd}", f"events={len(span)}"]
        if hits_str:
            bits.append(f"regex_hits=[{hits_str}]")
        lines.append(" ".join(bits))
    return "\n".join(lines)


@dataclass
class BackgroundCompactor:
    state: AgentState
    max_age_s: float = 60.0
    poll_s: float = 1.0
    _stop: asyncio.Event = field(init=False, default_factory=asyncio.Event)

    async def run(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            evicted = list(self.state.evict_older_than(self.max_age_s, now))
            if evicted:
                added = compact_spans(evicted)
                if added:
                    sep = "\n" if self.state.rolling_summary else ""
                    self.state.rolling_summary += sep + added
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_s)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
