"""UsageStats — token-spend telemetry extracted from LiteLLM streaming chunks.

Closes the Phase-1 "token-spend telemetry" item in design §8.

The type must tolerate the two usage shapes LiteLLM exposes in practice:

  - Anthropic-native: `input_tokens`, `output_tokens`,
    `cache_read_input_tokens`, `cache_creation_input_tokens`
  - OpenAI-compat: `prompt_tokens`, `completion_tokens`, optional
    `prompt_tokens_details.cached_tokens`

Plus it must be addable so per-cycle usage (across parser retries) and
per-session totals (across cycles) compose naturally.
"""

from __future__ import annotations

from tmuxllm.llm import UsageStats


def test_usage_stats_defaults_to_zero():
    u = UsageStats()
    assert u.input_tokens == 0
    assert u.output_tokens == 0
    assert u.cache_read_tokens == 0
    assert u.cache_creation_tokens == 0


def test_usage_stats_addition():
    a = UsageStats(input_tokens=10, output_tokens=5, cache_read_tokens=2)
    b = UsageStats(input_tokens=3, cache_creation_tokens=100)
    c = a + b
    assert c.input_tokens == 13
    assert c.output_tokens == 5
    assert c.cache_read_tokens == 2
    assert c.cache_creation_tokens == 100


def test_usage_stats_from_anthropic_native_dict():
    """LiteLLM's Anthropic backend surfaces the four native fields verbatim."""
    raw = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 80,
        "cache_creation_input_tokens": 20,
    }
    u = UsageStats.from_usage_obj(raw)
    assert u.input_tokens == 100
    assert u.output_tokens == 50
    assert u.cache_read_tokens == 80
    assert u.cache_creation_tokens == 20


def test_usage_stats_from_openai_shape_dict():
    """OpenAI-compat providers use prompt_tokens / completion_tokens + nested
    prompt_tokens_details.cached_tokens (cache read). No cache-creation signal
    in OpenAI shape — leave it at zero."""
    raw = {
        "prompt_tokens": 200,
        "completion_tokens": 75,
        "prompt_tokens_details": {"cached_tokens": 50},
    }
    u = UsageStats.from_usage_obj(raw)
    assert u.input_tokens == 200
    assert u.output_tokens == 75
    assert u.cache_read_tokens == 50
    assert u.cache_creation_tokens == 0


def test_usage_stats_from_object_with_attrs():
    """LiteLLM typically returns a pydantic-ish Usage object, not a dict."""

    class FakeUsage:
        input_tokens = 42
        output_tokens = 7
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 3

    u = UsageStats.from_usage_obj(FakeUsage())
    assert u.input_tokens == 42
    assert u.output_tokens == 7
    assert u.cache_creation_tokens == 3


def test_usage_stats_tolerates_none_fields():
    """LiteLLM sometimes emits None for missing fields instead of omitting them —
    from_usage_obj must coerce None → 0, not crash with a TypeError on int()."""
    raw = {
        "input_tokens": None,
        "output_tokens": 5,
        "cache_read_input_tokens": None,
        "cache_creation_input_tokens": None,
    }
    u = UsageStats.from_usage_obj(raw)
    assert u.input_tokens == 0
    assert u.output_tokens == 5
    assert u.cache_read_tokens == 0
    assert u.cache_creation_tokens == 0


def test_usage_stats_to_dict_has_stable_keys():
    """SessionLogger serialises via to_dict — the key names are the replay-log
    schema. Fix them here so a rename triggers a test failure, not a silent
    schema drift across log files."""
    u = UsageStats(
        input_tokens=1,
        output_tokens=2,
        cache_read_tokens=3,
        cache_creation_tokens=4,
    )
    assert u.to_dict() == {
        "input_tokens": 1,
        "output_tokens": 2,
        "cache_read_tokens": 3,
        "cache_creation_tokens": 4,
    }


def test_usage_stats_addition_with_non_usagestats_raises_typeerror():
    """`__add__` must return NotImplemented on unsupported types so Python
    raises a clean TypeError. Without this guard, `UsageStats() + None`
    crashes with a cryptic AttributeError on `.input_tokens`, which would
    mask real bugs if anything ever passed None to the operator directly
    (the `_merge_usage` helper in reasoner.py guards None, but public
    `+` should be safe for arbitrary callers)."""
    import pytest

    with pytest.raises(TypeError):
        UsageStats() + None  # type: ignore[operator]
    with pytest.raises(TypeError):
        UsageStats() + 5  # type: ignore[operator]


def test_usage_stats_is_truthy_only_when_nonzero():
    """Lets downstream code skip emitting a usage record for providers that
    don't report usage at all (all zeros) without threading Optional everywhere."""
    assert not UsageStats()
    assert UsageStats(input_tokens=1)
