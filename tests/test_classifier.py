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


def test_alt_screen_change_is_high():
    """Entering/exiting a TUI is a semantically important event — HIGH so it
    bumps the epoch immediately and the reasoner can observe the transition.
    (The in-TUI ACTIVITY drips are NOT filtered — the bucket's leak rate and
    max_wait watchdog decide what amounts to 'something' over time.)"""
    assert classify_tier(Kind.ALT_SCREEN_CHANGE, {}) is Tier.HIGH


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
    from tmuxllm.classifier import PatternMatcher

    m = PatternMatcher(_local_test_pattern())
    hits = m.scan("error: x\nerror: y\nerror: z")
    error_hits = [h for h in hits if h.name == "error"]
    # Report count, not N separate events.
    assert len(error_hits) == 1
    assert error_hits[0].count == 3


def test_matcher_multiple_distinct_patterns():
    """Two different patterns hit independently. Uses ad-hoc patterns
    rather than DEFAULT_PATTERNS so the test isn't coupled to which
    informational patterns are or aren't shipped."""
    import re as _re

    from tmuxllm.classifier import Pattern, PatternMatcher

    patterns = (
        Pattern("alpha", _re.compile(r"\balpha:\s")),
        Pattern("beta", _re.compile(r"\bbeta:\s")),
    )
    m = PatternMatcher(patterns)
    hits = m.scan("alpha: one\nbeta: two\n")
    names = {h.name for h in hits}
    assert names == {"alpha", "beta"}


def _local_test_pattern() -> tuple:
    """A test-only pattern matching `error:` for exercising matcher logic
    that doesn't depend on what's in the production DEFAULT_PATTERNS.
    Informational `error:` was deliberately removed from defaults — see
    classifier.py docstring for the architectural reason."""
    import re as _re

    from tmuxllm.classifier import Pattern

    return (Pattern("error", _re.compile(r"\berror:\s", _re.IGNORECASE)),)


def test_matcher_sample_returns_line_containing_match():
    """The sample must be the line where the match occurred, not the line before it."""
    from tmuxllm.classifier import PatternMatcher

    m = PatternMatcher(_local_test_pattern())
    text = "first line\nsecond line\nline with error: boom here\nlast line"
    hits = m.scan(text)
    error_hits = [h for h in hits if h.name == "error"]
    assert len(error_hits) == 1
    assert "error: boom here" in error_hits[0].sample


def test_matcher_sample_on_final_line_without_trailing_newline():
    from tmuxllm.classifier import PatternMatcher

    m = PatternMatcher(_local_test_pattern())
    text = "first\nsecond\nerror: final"
    hits = m.scan(text)
    error_hits = [h for h in hits if h.name == "error"]
    assert error_hits[0].sample == "error: final"


def test_matcher_sample_uses_first_match_line_when_multiple():
    """Dedup reports one hit per pattern; the sample should be from the FIRST match."""
    from tmuxllm.classifier import PatternMatcher

    m = PatternMatcher(_local_test_pattern())
    text = "error: alpha\nsome text\nerror: beta\nerror: gamma"
    hits = m.scan(text)
    error_hits = [h for h in hits if h.name == "error"]
    assert error_hits[0].count == 3
    assert "alpha" in error_hits[0].sample


def test_matcher_sample_truncated_to_120_chars():
    from tmuxllm.classifier import PatternMatcher

    m = PatternMatcher(_local_test_pattern())
    long_tail = "x" * 300
    text = f"padding\nerror: {long_tail}\nmore"
    hits = m.scan(text)
    error_hits = [h for h in hits if h.name == "error"]
    assert len(error_hits[0].sample) == 120


def test_password_pattern_is_marked_priority():
    """`sudo` echoes `Password:` and times out in seconds — the reasoner must
    bypass its settling window for this specific match so the LLM responds
    before the echo window closes (design §8 fast-password-echo risk)."""
    from tmuxllm.classifier import DEFAULT_PATTERNS

    password = next(p for p in DEFAULT_PATTERNS if p.name == "password")
    assert password.priority is True


def test_non_password_patterns_are_not_priority():
    """Priority is reserved for time-sensitive patterns. Everything else (errors,
    y/N prompts, REPL prompts) must go through the normal settling gate."""
    from tmuxllm.classifier import DEFAULT_PATTERNS

    for p in DEFAULT_PATTERNS:
        if p.name == "password":
            continue
        assert p.priority is False, f"{p.name} must not default to priority"


def test_matcher_propagates_priority_to_hit():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("sudo Password: ")
    pw_hit = next(h for h in hits if h.name == "password")
    assert pw_hit.priority is True


def test_matcher_non_priority_hits_have_priority_false():
    """yn_prompt is non-priority — it doesn't bypass settling, just wakes
    the agent up to attend to a waiting prompt."""
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Continue? [y/N] ")
    yn_hit = next(h for h in hits if h.name == "yn_prompt")
    assert yn_hit.priority is False
