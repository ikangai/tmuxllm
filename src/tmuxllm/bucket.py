"""Bucket primitives — Drip, BucketRelease, and `score_change`.

Separated from `state.py` so future consumers (compactor trigger, cache
heuristics, multi-source watchers) can import without state coupling. The
Shishi-Odoshi bucket itself still lives in `state.py` because it's intimate
with epoch/interrupt semantics; this module holds the data shapes it carries.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal


@dataclass(frozen=True)
class Drip:
    """One event's contribution to the bucket.

    Carries the score (output of `score_change`), the Kind that produced
    it, and a read-only view of the event's payload. Frozen so a tuple of
    Drips can ride freely between State, payload builder, and the session
    log without aliasing risk.

    `payload` is wrapped in MappingProxyType at construction so a downstream
    consumer mutating it doesn't poison the original Event's payload.
    """

    ts: float
    score: float
    kind: str
    payload: dict

    def __post_init__(self) -> None:
        if not isinstance(self.payload, MappingProxyType):
            # Frozen dataclass — set via object.__setattr__ to bypass the freeze.
            # Wrap whatever the caller passed in a read-only proxy.
            object.__setattr__(self, "payload", MappingProxyType(dict(self.payload)))


@dataclass(frozen=True)
class BucketRelease:
    """Structured snapshot of bucket contents at tip time.

    Travels in the rich payload alongside the snapshot — gives the reasoner
    the causal trajectory of what mattered since the last wake. v1 schema
    is intentionally minimal (3 fields); enrichment (highlights, aggregate
    counts) is deferred until benchmark data shows the LLM uses them.

    `cause` discriminates *why* the bucket tipped:
      - "capacity" — accumulated weight reached the bucket's capacity
      - "max_wait" — the watchdog fired with non-empty content
      - "priority" — a priority-bypass event forced an immediate drain
    """

    cause: Literal["capacity", "max_wait", "priority"]
    drips: tuple[Drip, ...]
    total_weight: float

    def to_dict(self) -> dict[str, Any]:
        """JSON-safe rendering for the rich payload and the session log.

        Schema is the public contract — keys here are load-bearing for
        downstream consumers (the reasoner reads it, the replay tooling
        parses it). Adding/removing keys is a breaking change.
        """
        return {
            "cause": self.cause,
            "drips": [
                {
                    "ts": d.ts,
                    "score": d.score,
                    "kind": d.kind,
                    # Convert MappingProxyType back to plain dict for JSON.
                    "payload": dict(d.payload),
                }
                for d in self.drips
            ],
            "total_weight": self.total_weight,
        }
