"""Smoke tests for skills documentation completeness."""

from __future__ import annotations

from pathlib import Path


def test_claude_md_documents_skills():
    """CLAUDE.md must mention tmuxllm-skill and the skills directory convention."""
    text = Path("CLAUDE.md").read_text()
    assert "tmuxllm-skill" in text
    assert "### Skills" in text


def test_meta_skill_mentions_skill_cli():
    """Meta-skill documents tmuxllm-skill verbs as Mode 3."""
    text = Path(".claude/skills/tmuxllm/SKILL.md").read_text()
    assert "tmuxllm-skill" in text
    assert "Three modes" in text
    assert "Mode 3" in text


def test_meta_skill_codebase_trio_path_is_current():
    """No stale references to the old examples/codebase-trio/ location;
    references should point at the bundled skill or use `tmuxllm-skill run codebase-trio`."""
    text = Path(".claude/skills/tmuxllm/SKILL.md").read_text()
    # Positive: at least one current reference exists.
    assert "src/tmuxllm/skills/codebase-trio" in text or "tmuxllm-skill run codebase-trio" in text
    # Negative: no stale `examples/codebase-trio` references.
    assert "examples/codebase-trio" not in text


def test_readme_documents_skills():
    """README.md surfaces the skills CLI to external readers."""
    text = Path("README.md").read_text()
    assert "tmuxllm-skill" in text
    # No stale `examples/codebase-trio` references in README.
    assert "examples/codebase-trio" not in text
