"""Tests for score_change — the weight function that decides how much each
event contributes to the bucket.

v1 has two channels: kind_baseline (per-Kind constant, replaces today's
hardcoded HIGH/LOW table) and priority_boost (payload-driven; sudo,
[y/N] etc.). A future revision adds content_weight (line-shape diff of
pane state); that's a separate plan.
"""

from __future__ import annotations

from tmuxllm.bucket import score_change
from tmuxllm.events import Event, Kind, Tier


def _ev(kind: Kind, payload: dict | None = None) -> Event:
    """Test helper — Tier is a no-op input to score_change in v1, but the
    Event dataclass requires it. Use HIGH so events match what the State
    actually sees post-Task-4."""
    return Event(ts=0.0, tier=Tier.HIGH, kind=kind, payload=payload or {})


def test_score_change_uses_kind_baseline_for_known_kinds():
    """Each Kind in _KIND_BASELINE produces its tabulated score. Pin a
    couple of representative values so accidental table edits trip the
    suite."""
    assert score_change(_ev(Kind.PROMPT_READY)) == 2.0
    assert score_change(_ev(Kind.CMD_CHANGE)) == 1.5
    assert score_change(_ev(Kind.TOOL_STARTED)) == 0.5
    assert score_change(_ev(Kind.ALT_SCREEN_CHANGE)) == 5.0
    assert score_change(_ev(Kind.ACTIVITY)) == 0.1


def test_score_change_unknown_kind_falls_back_to_default_1():
    """A Kind missing from _KIND_BASELINE (e.g. a future Kind added to
    events.py before bucket.py is updated) must not crash — fall back
    to a baseline of 1.0 so the system stays operational while the
    table catches up."""
    # Construct an Event with a real Kind whose baseline we then strip
    # at runtime — the test goal is "unknown to the table, default fires."
    from tmuxllm import bucket as bucket_mod

    # Save and restore the table around the test.
    original = bucket_mod._KIND_BASELINE.copy()
    try:
        bucket_mod._KIND_BASELINE.pop(Kind.SILENCE, None)
        assert score_change(_ev(Kind.SILENCE)) == 1.0
    finally:
        bucket_mod._KIND_BASELINE.clear()
        bucket_mod._KIND_BASELINE.update(original)


def test_score_change_priority_boost_adds_to_kind_baseline():
    """`payload['priority']=True` — set by patterns flagged with the
    priority bit (currently sudo's password prompt) — adds a constant
    boost on top of the kind baseline. The combined score is
    deliberately high enough to tip a fresh bucket on its own (next
    test pins this)."""
    base = score_change(_ev(Kind.PATTERN_MATCH))
    boosted = score_change(_ev(Kind.PATTERN_MATCH, {"priority": True}))
    assert boosted > base
    assert boosted - base >= 5.0  # boost is at least 5 weight


def test_score_change_priority_total_exceeds_default_capacity_10():
    """A single priority-flagged pattern hit must score high enough to
    tip a fresh bucket (default capacity=10). Otherwise sudo prompts
    would queue behind regular drip accumulation, defeating the
    priority bypass."""
    score = score_change(_ev(Kind.PATTERN_MATCH, {"priority": True, "name": "password"}))
    assert score >= 10.0


def test_score_change_no_payload_priority_means_no_boost():
    """The boost is gated on the explicit `priority` flag in payload.
    A regular pattern_match (e.g., a [y/N] prompt without priority)
    scores at the kind baseline only."""
    assert score_change(_ev(Kind.PATTERN_MATCH, {"name": "yn_prompt"})) == 3.0
    assert score_change(_ev(Kind.PATTERN_MATCH, {"priority": False})) == 3.0


def test_score_change_is_pure():
    """Same input → same output, no global state mutation. The bucket
    module's table is global, but score_change must not modify it."""
    ev = _ev(Kind.CMD_CHANGE, {"to": "ls"})
    results = [score_change(ev) for _ in range(100)]
    assert all(r == results[0] for r in results)


def test_score_change_swallows_malformed_payload():
    """If an Event's payload is somehow not a dict-like (a defensive
    failure from upstream classifier code), the priority lookup must
    not raise — the kind baseline alone applies. Telemetry must never
    crash the loop."""
    # Force a malformed payload via dataclass replace; Event normally
    # holds a dict.
    bad_event = Event(ts=0.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={})
    # Patch the payload attribute past the dataclass init to bypass any
    # constructor-time validation. The test asserts robustness in the
    # rare case payload was somehow corrupted.
    object.__setattr__(bad_event, "payload", "not-a-dict")  # type: ignore[arg-type]
    score = score_change(bad_event)
    assert score == 2.0  # kind baseline only, no boost
