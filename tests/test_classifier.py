from tmuxllm.classifier import classify_tier
from tmuxllm.events import Kind, Tier


def test_prompt_ready_is_high():
    assert classify_tier(Kind.PROMPT_READY, {}) is Tier.HIGH


def test_silence_is_high():
    assert classify_tier(Kind.SILENCE, {}) is Tier.HIGH


def test_pattern_match_is_high():
    assert classify_tier(Kind.PATTERN_MATCH, {}) is Tier.HIGH


def test_cmd_change_is_high():
    assert classify_tier(Kind.CMD_CHANGE, {}) is Tier.HIGH


def test_tool_started_is_high():
    assert classify_tier(Kind.TOOL_STARTED, {}) is Tier.HIGH


def test_mode_change_is_high():
    assert classify_tier(Kind.MODE_CHANGE, {}) is Tier.HIGH


def test_bell_is_high():
    assert classify_tier(Kind.BELL, {}) is Tier.HIGH


def test_pane_dead_is_high():
    assert classify_tier(Kind.PANE_DEAD, {}) is Tier.HIGH


def test_activity_default_is_low():
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 5}) is Tier.LOW


def test_activity_high_rate_is_noise():
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 20}) is Tier.NOISE


def test_activity_no_rate_is_low():
    assert classify_tier(Kind.ACTIVITY, {}) is Tier.LOW
