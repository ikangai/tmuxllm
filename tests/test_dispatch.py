"""Tests for src/tmuxllm/dispatch.py — intent → skill routing."""

from __future__ import annotations

from pathlib import Path

from tmuxllm.dispatch import _tokenize, match_skill
from tmuxllm.skills import SkillSpec


def _spec(name: str, description: str) -> SkillSpec:
    """Build a SkillSpec without touching disk — dispatch only reads
    name/description. Path/body are unused by the scorer."""
    return SkillSpec(name=name, description=description, path=Path("/nonexistent"), body="")


def test_tokenize_lowercases_and_drops_stopwords():
    assert _tokenize("Make a Journal of this Codebase") == ["journal", "codebase"]


def test_tokenize_drops_short_tokens():
    """Tokens under 3 chars are noise (a, an, of, in, on, etc.). Even
    if they slip past the stopword list, length filter catches them."""
    assert "a" not in _tokenize("a quick test")
    assert "test" in _tokenize("a quick test")


def test_tokenize_splits_on_punctuation():
    """Skill descriptions often have hyphens, parens, slashes."""
    tokens = _tokenize("Two-agent codebase journal (writer + reviewer)")
    assert "agent" in tokens
    assert "codebase" in tokens
    assert "journal" in tokens
    assert "writer" in tokens
    assert "reviewer" in tokens


def test_match_returns_none_for_empty_intent():
    skills = [_spec("foo", "bar baz")]
    assert match_skill("", skills) is None
    assert match_skill("   ", skills) is None
    # All-stopwords intent has no content tokens.
    assert match_skill("the and a", skills) is None


def test_match_returns_none_when_no_skills():
    assert match_skill("anything goes here", []) is None


def test_match_finds_skill_via_name_overlap():
    """A one-word content intent that names the skill should match."""
    skills = [
        _spec("codebase-trio", "Two-agent codebase journal"),
        _spec("dev-env-setup", "Create a fresh venv and run tests"),
    ]
    m = match_skill("codebase journal please", skills)
    assert m is not None
    assert m.name == "codebase-trio"


def test_match_finds_skill_via_description_overlap():
    """When the intent doesn't name the skill but maps to a content word
    in the description, the dispatch should still route."""
    skills = [
        _spec("dev-env-setup", "Create a fresh venv and run pytest"),
        _spec("codebase-trio", "Two-agent codebase journal"),
    ]
    m = match_skill("set up venv and run pytest", skills)
    assert m is not None
    # "venv" and "pytest" are in dev-env-setup's description.
    assert m.name == "dev-env-setup"


def test_match_returns_none_below_threshold():
    """A single weak description hit on a long intent shouldn't win."""
    skills = [_spec("audit-tests", "Look for missing test coverage in commits")]
    # "deploy" doesn't appear anywhere; intent has 4 content words; coverage
    # is 0/4 = 0.0 → below threshold.
    assert match_skill("deploy the new release pipeline urgently", skills) is None


def test_match_returns_none_when_ambiguous():
    """Two skills with the same description content tie → no winner."""
    skills = [
        _spec("alpha", "manage codebase journal entries"),
        _spec("beta", "produce codebase journal output"),
    ]
    # Intent has just "journal codebase"; both skills cover both tokens
    # equally (no name overlap, identical desc coverage). Tie → None.
    assert match_skill("journal codebase", skills) is None


def test_match_name_overlap_beats_description_overlap():
    """A skill whose NAME contains the intent token should win against
    one whose only mention is in the description."""
    skills = [
        _spec("journal-tool", "manages stuff"),
        _spec("other-tool", "produces a journal sometimes"),
    ]
    m = match_skill("journal", skills)
    assert m is not None
    assert m.name == "journal-tool"


def test_match_codebase_trio_vs_mono_disambiguates_on_journal_word():
    """The two bundled codebase-trio variants differ: pair's description
    contains 'journal', mono's does not. An intent mentioning 'journal'
    should route to pair."""
    pair_desc = (
        "Two-agent codebase journal (writer + reviewer) over a "
        "deterministically pre-computed context bundle"
    )
    mono_desc = (
        "Single-conversation role-cycling variant of codebase-trio — one "
        "tmuxllm agent performs writer and reviewer roles in sequence"
    )
    skills = [
        _spec("codebase-trio", pair_desc),
        _spec("codebase-trio-mono", mono_desc),
    ]
    m = match_skill("make a journal of this codebase", skills)
    assert m is not None
    assert m.name == "codebase-trio"
