"""The bundled codebase-trio skill is discoverable and invocable."""

from __future__ import annotations

import os
import subprocess
import sys


def test_codebase_trio_skill_is_discovered():
    """`tmuxllm-skill list` includes codebase-trio out of the box."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "codebase-trio" in r.stdout


def test_codebase_trio_skill_run_sh_dry_run():
    """`run codebase-trio --dry-run` shows the run.sh path."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "codebase-trio", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "tmuxllm/skills/codebase-trio/run.sh" in r.stdout
