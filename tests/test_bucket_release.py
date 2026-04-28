"""Tests for Drip and BucketRelease — pure data shapes, no tipping logic.

The shape is the public surface of the bucket-as-content-carrier work: it
flows through `AgentState.last_release`, into the rich payload, and into
the SessionLogger as a `bucket_release` record. Pin the schema here so
later tasks (and downstream consumers) can rely on it.
"""

from __future__ import annotations

import pytest

from tmuxllm.bucket import BucketRelease, Drip


def test_drip_is_immutable_and_carries_score_kind_payload():
    """A Drip captures one event's contribution to the bucket — score, the
    Kind that produced it, and the payload (for downstream inspection). It
    must be hashable / immutable so freezing it inside a tuple-of-Drips is
    safe to share between the State and the payload builder."""
    d = Drip(ts=1.0, score=2.5, kind="cmd_change", payload={"to": "ls"})
    assert d.score == 2.5
    assert d.kind == "cmd_change"
    assert d.payload == {"to": "ls"}
    with pytest.raises((AttributeError, TypeError)):
        d.score = 99.0  # type: ignore[misc]


def test_drip_payload_is_read_only():
    """The payload escape-hatch — a dict — must be guarded so a downstream
    consumer modifying it doesn't poison the original Event's payload. The
    State holds the canonical event; Drip carries a mapping view of its
    payload."""
    d = Drip(ts=0.0, score=1.0, kind="prompt_ready", payload={"k": "v"})
    with pytest.raises(TypeError):
        d.payload["k"] = "mutated"  # type: ignore[index]


def test_bucket_release_drips_are_ordered_by_arrival():
    """The reasoner reads `drips` top-to-bottom as a timeline. Order is
    guaranteed by the tuple — re-ordering would silently misrepresent
    causality."""
    drips = (
        Drip(ts=1.0, score=1.5, kind="cmd_change", payload={}),
        Drip(ts=2.0, score=0.5, kind="tool_started", payload={}),
        Drip(ts=3.0, score=2.0, kind="prompt_ready", payload={}),
    )
    rel = BucketRelease(cause="capacity", drips=drips, total_weight=4.0)
    assert rel.drips == drips
    assert [d.ts for d in rel.drips] == [1.0, 2.0, 3.0]


def test_bucket_release_total_weight_sums_drip_scores():
    """`total_weight` is the field the reasoner reads to gauge "how much
    happened since I last looked." It must equal the sum of drip scores
    at construction; the dataclass doesn't recompute it (the bucket has
    that responsibility — kept ouf of the data shape so the dataclass
    stays pure)."""
    drips = (
        Drip(ts=0.0, score=1.5, kind="cmd_change", payload={}),
        Drip(ts=0.1, score=2.0, kind="prompt_ready", payload={}),
    )
    rel = BucketRelease(cause="capacity", drips=drips, total_weight=3.5)
    assert rel.total_weight == 3.5


def test_bucket_release_serialises_to_dict_for_payload():
    """`to_dict` is the JSON-safe shape that rides in the rich payload
    and the SessionLogger record. Schema must be:
        {cause: str, drips: [...], total_weight: float}
    Adding/removing keys is a public contract change — pinned here."""
    rel = BucketRelease(
        cause="max_wait",
        drips=(Drip(ts=1.5, score=2.0, kind="prompt_ready", payload={"pid": 42}),),
        total_weight=2.0,
    )
    d = rel.to_dict()
    assert set(d.keys()) == {"cause", "drips", "total_weight"}
    assert d["cause"] == "max_wait"
    assert d["total_weight"] == 2.0
    assert isinstance(d["drips"], list)
    assert len(d["drips"]) == 1
    assert set(d["drips"][0].keys()) == {"ts", "score", "kind", "payload"}


def test_bucket_release_accepts_bootstrap_cause():
    """The wake-gate design (`docs/plans/2026-04-29-bucket-as-wake-gate.md`)
    adds a fourth `cause` literal: "bootstrap". Empty drips, zero weight —
    emitted by `agent.run_agent` before reason_loop starts so the first
    wait_for_release call isn't deadlocked."""
    rel = BucketRelease(cause="bootstrap", drips=(), total_weight=0.0)
    assert rel.cause == "bootstrap"
    assert rel.drips == ()
    assert rel.total_weight == 0.0
    d = rel.to_dict()
    assert d["cause"] == "bootstrap"
    assert d["drips"] == []
    assert d["total_weight"] == 0.0


def test_bucket_release_to_dict_preserves_drip_payload_keys():
    """Drip.payload may carry arbitrary diagnostic keys (priority pattern
    name, command transitions). Serialisation must not drop or rename
    them — the LLM and the replay tooling both read these fields."""
    rel = BucketRelease(
        cause="priority",
        drips=(
            Drip(
                ts=0.0,
                score=10.0,
                kind="pattern_match",
                payload={"name": "password", "priority": True, "count": 1},
            ),
        ),
        total_weight=10.0,
    )
    d = rel.to_dict()
    assert d["drips"][0]["payload"] == {"name": "password", "priority": True, "count": 1}
