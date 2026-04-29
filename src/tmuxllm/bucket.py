"""Bucket primitives — Drip, BucketRelease, and `score_change`.

Separated from `state.py` so future consumers (compactor trigger, cache
heuristics, multi-source watchers) can import without state coupling. The
Shishi-Odoshi bucket itself still lives in `state.py` because it's intimate
with epoch/interrupt semantics; this module holds the data shapes it carries.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from .events import Kind

if TYPE_CHECKING:
    from .events import Event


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
      - "bootstrap" — cold-start synthetic release emitted by the agent
        before reason_loop starts, so the first wait_for_release call
        isn't deadlocked. Empty drips, zero total_weight.
    """

    cause: Literal["capacity", "max_wait", "priority", "bootstrap"]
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


# Per-Kind baseline weights. Replaces the hardcoded `_HIGH` set in the
# Classifier — every event now drips into the bucket with a baseline
# proportional to its informational importance, and the bucket decides
# when those baselines tip.
#
# Capacity stays at 10.0 (default ShishiOdoshiBucket), so the math is:
# a typical fast `ls` emits 4 events
#   CMD_CHANGE (shell→cmd) + TOOL_STARTED + PROMPT_READY + CMD_CHANGE (cmd→shell)
#   1.5 + 0.5 + 2.0 + 1.5 = 5.5
# → does not tip on its own; two consecutive `ls`es accumulate to 11 → tips.
# Numbers are starting values; tuning protocol in the plan's appendix.
_KIND_BASELINE: dict[Kind, float] = {
    Kind.ACTIVITY: 0.1,
    Kind.SILENCE: 0.5,
    Kind.BELL: 2.0,
    Kind.CMD_CHANGE: 1.5,
    Kind.PROMPT_READY: 2.0,
    Kind.TOOL_STARTED: 0.5,
    Kind.MODE_CHANGE: 1.0,
    Kind.ALT_SCREEN_CHANGE: 5.0,
    Kind.PATTERN_MATCH: 3.0,
    # CONTENT_CHANGED is a near-duplicate signal of ACTIVITY (raw output
    # from pipe-pane); same baseline, but carries `chars_delta` for the
    # eventual content_weight channel (deferred plan).
    Kind.CONTENT_CHANGED: 0.1,
    # HEARTBEAT — small enough not to tip on its own. Its job is to keep
    # `_first_nonempty_mono` ticking on a totally silent pane so the
    # max_wait watchdog still fires within `heartbeat_s + max_wait_s`.
    # If a real event lands first, this drip rides along in the release;
    # the LLM treats it as a "nothing-much-happened" marker.
    Kind.HEARTBEAT: 0.1,
    # PANE_DEAD intentionally absent — handled via the priority path,
    # never via routine baseline accumulation.
}

# Boost applied when an event's payload carries `priority=True`. Sized
# so that a single priority-flagged pattern hit (sudo password prompt)
# scores high enough on its own to tip a fresh capacity-10 bucket —
# preserving the time-sensitive bypass that existed pre-revision.
_PRIORITY_BOOST: float = 10.0

# Default baseline for a Kind missing from _KIND_BASELINE. A new Kind
# added to events.py won't crash the loop; it scores 1.0 until the
# table catches up.
_DEFAULT_KIND_BASELINE: float = 1.0


def _priority_boost(payload: Any) -> float:
    """Return the priority boost iff payload['priority'] is truthy.

    Defensive against malformed payloads — telemetry must never crash
    the loop. Non-dict payloads (which shouldn't reach here in practice)
    return 0.0.
    """
    boost = 0.0
    with contextlib.suppress(Exception):
        if payload.get("priority"):
            boost = _PRIORITY_BOOST
    return boost


def score_change(event: Event) -> float:
    """Weighted importance of this event for bucket accumulation.

    Two additive channels in v1:

      - **kind_baseline**: per-Kind constant from `_KIND_BASELINE`. This
        replaces the structural HIGH/LOW classification — every event
        now contributes a weight, no implicit bypass.
      - **priority_boost**: payload-driven (sudo, [y/N]). High enough on
        its own to tip a freshly drained bucket, preserving the existing
        priority semantics.

    A future revision adds a third channel — `content_weight`, the
    line-shape diff between consecutive pane snapshots. That requires
    snapshot threading from Sensor to State; deferred to a separate plan.

    Pure function: same input → same output. No I/O, no globals beyond
    the kind-baseline table (which is module-level constant data).
    """
    baseline = _KIND_BASELINE.get(event.kind, _DEFAULT_KIND_BASELINE)
    return baseline + _priority_boost(event.payload)
