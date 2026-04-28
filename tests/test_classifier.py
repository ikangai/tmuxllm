from tmuxllm.classifier import classify_tier
from tmuxllm.events import Kind, Tier

# Post-revision (`docs/plans/2026-04-28-bucket-as-content-carrier.md`):
# the classifier no longer routes a structural HIGH bypass. Per-Kind
# importance lives in `bucket.score_change`'s _KIND_BASELINE table; the
# classifier's only remaining job is the NOISE filter on high-rate
# ACTIVITY. Tests below pin that residual contract.


def test_classify_tier_no_longer_returns_high():
    """No Kind classifies as HIGH anymore — the bypass is gone. Sanity:
    a representative spread of kinds all return non-HIGH."""
    for kind in (
        Kind.PROMPT_READY,
        Kind.CMD_CHANGE,
        Kind.TOOL_STARTED,
        Kind.PATTERN_MATCH,
        Kind.PANE_DEAD,
        Kind.ALT_SCREEN_CHANGE,
        Kind.BELL,
        Kind.MODE_CHANGE,
        Kind.SILENCE,
    ):
        assert classify_tier(kind, {}) is not Tier.HIGH, kind


def test_activity_default_is_low():
    """Sub-noise ACTIVITY is still LOW (the historical default — drips
    into the bucket like every other non-NOISE event)."""
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 5}) is Tier.LOW


def test_activity_high_rate_is_noise():
    """The one remaining classifier rule: rate_hz > 10 → NOISE → dropped
    in `AgentState.push` before the event ever reaches the bucket."""
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 20}) is Tier.NOISE


def test_activity_no_rate_is_low():
    assert classify_tier(Kind.ACTIVITY, {}) is Tier.LOW


def test_classify_tier_returns_low_for_non_activity_non_noise():
    """Every other Kind (CMD_CHANGE, PROMPT_READY, etc.) classifies as
    LOW. The Tier is no longer load-bearing for the wake decision; the
    bucket's score_change does that work via _KIND_BASELINE."""
    for kind in (Kind.CMD_CHANGE, Kind.PROMPT_READY, Kind.PATTERN_MATCH):
        assert classify_tier(kind, {}) is Tier.LOW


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


def test_needs_config_pattern_catches_command_not_found():
    """Most concrete needs-intervention case: the user invoked a tool
    the system doesn't have. Retrying with variants won't help; the
    LLM should bail."""
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("zsh: command not found: mail\n")
    needs_config = [h for h in hits if h.name == "needs_config"]
    assert len(needs_config) == 1


def test_needs_config_pattern_catches_postfix_hostname():
    """The exact failure mode that motivated this pattern: postfix
    can't validate its own hostname — config issue, agent can't fix."""
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("unknown: fatal: unable to use my own hostname\n")
    assert any(h.name == "needs_config" for h in hits)


def test_needs_config_pattern_catches_not_configured():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Error: postfix is not configured for this domain\n")
    assert any(h.name == "needs_config" for h in hits)


def test_auth_required_pattern_catches_401():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("HTTP/1.1 401 Unauthorized\n")
    assert any(h.name == "auth_required" for h in hits)


def test_auth_required_pattern_catches_invalid_credentials():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Error: Invalid credentials\n")
    assert any(h.name == "auth_required" for h in hits)


def test_auth_required_pattern_catches_token_expired():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Auth error: token has expired, please re-authenticate\n")
    assert any(h.name == "auth_required" for h in hits)


def test_service_unavailable_catches_connection_refused():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("curl: (7) Failed to connect to localhost: Connection refused\n")
    assert any(h.name == "service_unavailable" for h in hits)


def test_service_unavailable_catches_dns_failure():
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("curl: (6) Could not resolve host: nonexistent.invalid\n")
    assert any(h.name == "service_unavailable" for h in hits)


def test_intervention_patterns_are_not_priority():
    """Needs-intervention patterns wake the agent up but don't bypass
    settling. Only password (echo-window-time-sensitive) is priority."""
    from tmuxllm.classifier import DEFAULT_PATTERNS

    intervention = {"needs_config", "auth_required", "service_unavailable"}
    for p in DEFAULT_PATTERNS:
        if p.name in intervention:
            assert p.priority is False, f"{p.name} must not be priority"


def test_intervention_patterns_do_not_match_normal_output():
    """False-positive guard: routine command output that mentions config /
    network words must NOT trigger the wake-up. Patterns are tuned for
    diagnostic phrases, not casual mentions."""
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    benign = (
        "Reading configuration from /etc/foo.conf\n"
        "Connected to host successfully\n"
        "Authentication succeeded\n"
        "Found 3 commands matching the pattern\n"
    )
    hits = m.scan(benign)
    intervention = {"needs_config", "auth_required", "service_unavailable"}
    triggered = [h.name for h in hits if h.name in intervention]
    assert triggered == [], f"false positive on benign output: {triggered}"


def test_matcher_non_priority_hits_have_priority_false():
    """yn_prompt is non-priority — it doesn't bypass settling, just wakes
    the agent up to attend to a waiting prompt."""
    from tmuxllm.classifier import DEFAULT_PATTERNS, PatternMatcher

    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Continue? [y/N] ")
    yn_hit = next(h for h in hits if h.name == "yn_prompt")
    assert yn_hit.priority is False
