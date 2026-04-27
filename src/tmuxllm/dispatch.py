"""Intent → skill dispatch for `tmuxllm <intent>`.

Layered routing. Layer 1 is cheap token-overlap scoring against skill
names + descriptions; Layer 2 (LLM-mediated disambiguation) is deferred
until ambiguous cases turn up in real use.

Returns the best-matching skill or None. None means: fall through to the
existing fresh-agent path. The dispatch layer is non-destructive — when
in doubt, it stays out of the way.

See docs/plans/2026-04-26-skills-architecture.md §"Phase 2 framing"
for the dual-surface CLI rationale: `tmuxllm '<intent>'` is the human
surface (dispatched), `tmuxllm-skill <name>` is the program surface
(precise).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .skills import SkillSpec

# Stopwords curated for short imperative intents. Keeping content words
# like "journal", "codebase", "audit", "deploy", "review" — losing
# articles, common auxiliaries, prepositions, and softeners. Verbs like
# "make"/"get"/"set" are stopwords because the content noun usually
# carries the dispatchable signal ("make a journal" → journal).
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "are",
        "was",
        "were",
        "been",
        "being",
        "does",
        "did",
        "doing",
        "have",
        "has",
        "had",
        "having",
        "for",
        "with",
        "from",
        "about",
        "into",
        "this",
        "that",
        "these",
        "those",
        "its",
        "our",
        "ours",
        "but",
        "please",
        "could",
        "would",
        "can",
        "will",
        "want",
        "wants",
        "wanted",
        "make",
        "makes",
        "made",
        "get",
        "gets",
        "got",
        "set",
        "sets",
    },
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _tokenize(text: str) -> list[str]:
    """Lowercase, split on non-alnum, drop stopwords and tokens shorter than 3 chars."""
    return [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS and len(t) >= 3]


@dataclass(frozen=True)
class Match:
    """A scored skill match. Exposed so callers can log/print the score."""

    skill: SkillSpec
    score: float
    matched_tokens: frozenset[str]


def _score_skill(intent_tokens: frozenset[str], skill: SkillSpec) -> Match:
    """Score one skill against an intent.

    Names contribute 2x weight; description tokens 1x. Final score is
    intent-coverage (fraction of intent tokens matched anywhere in the
    skill) lifted by a small raw-score multiplier so a skill that hits
    on an intent token via its name beats one that hits via description
    alone, even at equal coverage.
    """
    name_tokens = frozenset(_tokenize(skill.name))
    desc_tokens = frozenset(_tokenize(skill.description))
    name_hits = intent_tokens & name_tokens
    desc_hits = (intent_tokens & desc_tokens) - name_hits
    if not intent_tokens:
        return Match(skill=skill, score=0.0, matched_tokens=frozenset())
    coverage = (len(name_hits) + len(desc_hits)) / len(intent_tokens)
    raw_score = 2 * len(name_hits) + len(desc_hits)
    score = coverage * (1.0 + min(raw_score, 5) / 10)
    return Match(skill=skill, score=score, matched_tokens=name_hits | desc_hits)


def match_skill(
    intent: str,
    skills: list[SkillSpec],
    min_score: float = 0.5,
    tie_margin: float = 0.05,
) -> SkillSpec | None:
    """Return the best-matching skill for the intent, or None.

    Returns None if any of:
      - the intent has no tokenizable content words
      - the top score is below `min_score`
      - the top two skills are within `tie_margin` of each other (ambiguous)

    `min_score=0.5` is calibrated so a single name-overlap on a one-word
    intent (e.g. `tmuxllm "journal"` → codebase-trio) clears the bar,
    but a single description-overlap on a longer intent does not.
    """
    intent_tokens = frozenset(_tokenize(intent))
    if not intent_tokens or not skills:
        return None
    scored = sorted(
        (_score_skill(intent_tokens, s) for s in skills),
        key=lambda m: m.score,
        reverse=True,
    )
    top = scored[0]
    if top.score < min_score:
        return None
    if len(scored) > 1 and (top.score - scored[1].score) < tie_margin:
        return None
    return top.skill
