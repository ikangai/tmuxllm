"""The bundled `system/spawn-archetype` skill ships its archetype catalog.

This skill is prompt-only (no run.sh) — the LLM reads the chosen
archetype, asks the user the personalization questions, composes a
persona, and shells out to `system/spawn-agent`. These tests verify
the catalog is on disk and discoverable; the LLM-mediated procedure
itself is covered indirectly by exercising the skill end-to-end with
a real model (deferred until budget is available).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_ARCHETYPE_DIR = (
    Path(__file__).parent.parent
    / "src"
    / "tmuxllm"
    / "skills"
    / "system"
    / "spawn-archetype"
    / "archetypes"
)

# Pinning the archetype list as a contract — adding a new archetype is
# fine, but removing one breaks downstream callers (skills that compose
# spawn-archetype expect these to be available). New archetypes added
# here on every commit that adds a file under archetypes/.
_BUNDLED_ARCHETYPES = ("calendar", "code-review", "email", "monitor", "scheduler")


def test_spawn_archetype_skill_is_discovered():
    """`tmuxllm-skill list` includes system/spawn-archetype out of the box."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "system/spawn-archetype" in r.stdout


def test_archetype_catalog_present():
    """All bundled archetypes are on disk with non-empty content."""
    assert _ARCHETYPE_DIR.is_dir(), f"archetypes dir missing: {_ARCHETYPE_DIR}"
    for name in _BUNDLED_ARCHETYPES:
        path = _ARCHETYPE_DIR / f"{name}.md"
        assert path.is_file(), f"archetype missing: {path}"
        # Sanity: each template names the role and has some body.
        text = path.read_text()
        assert len(text) > 200, f"archetype {name} suspiciously short"
        assert f"Archetype: {name}" in text or f"# Archetype: {name}" in text


@pytest.mark.parametrize("archetype", _BUNDLED_ARCHETYPES)
def test_archetype_template_has_required_sections(archetype):
    """Each archetype must name (a) recommended profile, (b) domain
    questions for personalization, (c) a persona template the skill
    fills in. These are the structural contract that
    `system/spawn-archetype` relies on."""
    text = (_ARCHETYPE_DIR / f"{archetype}.md").read_text()
    assert "Recommended profile" in text, f"{archetype} missing 'Recommended profile' section"
    assert "Domain questions" in text, f"{archetype} missing 'Domain questions' section"
    assert "Persona template" in text, f"{archetype} missing 'Persona template' section"


@pytest.mark.parametrize("archetype", _BUNDLED_ARCHETYPES)
def test_archetype_template_mentions_pane_discipline(archetype):
    """Every persona template must include pane-discipline guidance —
    the soak finding that triggered Phase 5's archetype design.
    Without this, a spawned specialist agent has the same pane-bloat
    failure mode the yt-soak hit."""
    text = (_ARCHETYPE_DIR / f"{archetype}.md").read_text()
    # Either explicit "pane discipline" mention or guidance against
    # `cat`-ing large files into the pane (which is the operational
    # form of the rule).
    assert (
        "pane discipline" in text.lower()
        or "do not `cat`" in text.lower()
        or "do not cat" in text.lower()
        or "never `cat`" in text.lower()
        or "never cat" in text.lower()
    ), f"{archetype} missing pane-discipline guidance"


def test_skill_md_lists_all_archetypes():
    """The SKILL.md procedure lists each bundled archetype by name so
    the LLM picks from a real inventory (not from training-data guesses)."""
    skill_md = _ARCHETYPE_DIR.parent / "SKILL.md"
    text = skill_md.read_text()
    for name in _BUNDLED_ARCHETYPES:
        assert f"**{name}**" in text, f"SKILL.md doesn't mention archetype {name!r}"
