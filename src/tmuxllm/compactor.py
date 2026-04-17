from __future__ import annotations

from collections import Counter

from .events import Event, Kind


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
