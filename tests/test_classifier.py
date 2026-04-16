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


def test_matcher_finds_password_prompt():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("please enter sudo Password: ")
    assert any(h.name == "password" for h in hits)


def test_matcher_finds_yn_prompt():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Overwrite existing file? [y/N] ")
    assert any(h.name == "yn_prompt" for h in hits)


def test_matcher_no_false_match():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    assert m.scan("just some output") == []


def test_matcher_dedups_within_scan():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("error: x\nerror: y\nerror: z")
    error_hits = [h for h in hits if h.name == "error"]
    # Report count, not N separate events.
    assert len(error_hits) == 1
    assert error_hits[0].count == 3


def test_matcher_multiple_distinct_patterns():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("error: boom\nfatal: kaboom\n")
    names = {h.name for h in hits}
    assert names == {"error", "fatal"}
