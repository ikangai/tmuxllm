import dataclasses

import pytest


def test_load_claude_opus_profile():
    from tmuxllm.providers import load_profile, resolve_profile

    p = load_profile(resolve_profile("claude-opus"))
    assert p.model.startswith("anthropic/")
    assert p.settling_window_ms == 300
    assert p.snapshot_scrollback_lines == 200
    assert p.context_window == 200_000


def test_profile_is_frozen():
    from tmuxllm.providers import load_profile, resolve_profile

    p = load_profile(resolve_profile("claude-opus"))
    with pytest.raises(dataclasses.FrozenInstanceError):
        p.model = "something-else"  # type: ignore[misc]


def test_profile_optional_api_overrides_default_none():
    from tmuxllm.providers import load_profile, resolve_profile

    p = load_profile(resolve_profile("claude-opus"))
    assert p.api_base is None
    assert p.api_key_env is None


def test_load_profile_missing_file_raises():
    from tmuxllm.providers import load_profile

    with pytest.raises(FileNotFoundError):
        load_profile("config/providers/does-not-exist.yaml")


def test_load_profile_rejects_unknown_field(tmp_path):
    from tmuxllm.providers import load_profile

    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "model: x\n"
        "context_window: 1\n"
        "tool_use_native: true\n"
        "prompt_caching: false\n"
        "settling_window_ms: 1\n"
        "layer2_max_events: 1\n"
        "layer2_max_age_s: 1\n"
        "snapshot_scrollback_lines: 1\n"
        "mystery_field: 42\n"
    )
    with pytest.raises(TypeError):
        load_profile(bad)


def test_load_profile_rejects_empty_file(tmp_path):
    from tmuxllm.providers import load_profile

    empty = tmp_path / "empty.yaml"
    empty.write_text("")
    with pytest.raises(ValueError, match="empty"):
        load_profile(empty)


def test_load_profile_rejects_non_mapping_yaml(tmp_path):
    from tmuxllm.providers import load_profile

    bad = tmp_path / "list.yaml"
    bad.write_text("- item1\n- item2\n")
    with pytest.raises(ValueError, match="mapping"):
        load_profile(bad)


def test_profile_defaults_haiku_fallback_disabled():
    """Haiku fallback is opt-in per profile — default off so existing
    profiles without the field keep deterministic-only compaction."""
    from tmuxllm.providers import Profile

    p = Profile(
        model="x",
        context_window=1,
        tool_use_native=True,
        prompt_caching=False,
        settling_window_ms=1,
        layer2_max_events=1,
        layer2_max_age_s=1,
        snapshot_scrollback_lines=1,
    )
    assert p.haiku_fallback_model is None
    assert p.haiku_fallback_trigger_chars == 8_000


def test_profile_can_enable_haiku_fallback(tmp_path):
    """A profile YAML with the new fields round-trips cleanly."""
    from tmuxllm.providers import load_profile

    pf = tmp_path / "with-haiku.yaml"
    pf.write_text(
        "model: anthropic/claude-opus-4-7\n"
        "context_window: 200000\n"
        "tool_use_native: true\n"
        "prompt_caching: true\n"
        "settling_window_ms: 300\n"
        "layer2_max_events: 64\n"
        "layer2_max_age_s: 60\n"
        "snapshot_scrollback_lines: 200\n"
        "haiku_fallback_model: anthropic/claude-haiku-4-5\n"
        "haiku_fallback_trigger_chars: 6000\n"
    )
    p = load_profile(pf)
    assert p.haiku_fallback_model == "anthropic/claude-haiku-4-5"
    assert p.haiku_fallback_trigger_chars == 6_000
