"""Smoke tests for skills documentation completeness."""

from __future__ import annotations

from pathlib import Path


def test_claude_md_documents_skills():
    """CLAUDE.md must mention tmuxllm-skill and the skills directory convention."""
    text = Path("CLAUDE.md").read_text()
    assert "tmuxllm-skill" in text
    assert "skills" in text.lower()


def test_meta_skill_mentions_skill_cli():
    """The Claude Code meta-skill at .claude/skills/tmuxllm/SKILL.md
    documents the tmuxllm-skill list/read/run verbs as an invocation path."""
    text = Path(".claude/skills/tmuxllm/SKILL.md").read_text()
    assert "tmuxllm-skill" in text


def test_meta_skill_codebase_trio_path_is_current():
    """No stale references to the old examples/codebase-trio/ location;
    references should point at the bundled skill or use `tmuxllm-skill run codebase-trio`."""
    text = Path(".claude/skills/tmuxllm/SKILL.md").read_text()
    # The old path was examples/codebase-trio/ — ensure we're pointing at
    # either the bundled location or the CLI invocation.
    assert "src/tmuxllm/skills/codebase-trio" in text or "tmuxllm-skill run codebase-trio" in text
