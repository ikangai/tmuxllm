"""The bundled codebase-trio-mono skill is discoverable and invocable.

The mono variant tests the substrate-purity claim that role specialisation
can be done with `cat $SKILL_DIR/roles/<role>.md`. See SKILL.md for the
hypothesis being tested empirically.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_codebase_trio_mono_skill_is_discovered():
    """`tmuxllm-skill list` includes codebase-trio-mono out of the box."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "codebase-trio-mono" in r.stdout


def test_codebase_trio_mono_skill_run_sh_dry_run():
    """`run codebase-trio-mono --dry-run` shows the run.sh path."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "codebase-trio-mono", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "tmuxllm/skills/codebase-trio-mono/run.sh" in r.stdout


def test_codebase_trio_mono_role_lenses_present():
    """The roles/*.md lens files ship with the skill — substrate-purity
    requires them to be on disk where the agent can `cat` them."""
    skill_dir = Path(__file__).parent.parent / "src" / "tmuxllm" / "skills" / "codebase-trio-mono"
    writer = skill_dir / "roles" / "writer.md"
    reviewer = skill_dir / "roles" / "reviewer.md"
    assert writer.is_file(), f"writer lens missing at {writer}"
    assert reviewer.is_file(), f"reviewer lens missing at {reviewer}"
    # Sanity: each lens names its role in the H1, so an agent that cats
    # the wrong file gets immediate feedback rather than silently doing
    # the wrong job.
    assert "Role: Writer" in writer.read_text()
    assert "Role: Reviewer" in reviewer.read_text()
