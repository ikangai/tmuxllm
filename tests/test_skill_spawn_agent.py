"""The bundled `system/spawn-agent` skill is discoverable and invocable.

The skill is a thin wrapper around `tmuxllm spawn`; running it with
real flags would actually spawn a supervisor, so this test stays at
the discovery / dry-run level. End-to-end coverage of the underlying
spawn flow lives in tests/test_persistent_cli.py.
"""

from __future__ import annotations

import os
import subprocess
import sys


def test_spawn_agent_skill_is_discovered():
    """`tmuxllm-skill list` includes system/spawn-agent out of the box."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "system/spawn-agent" in r.stdout


def test_spawn_agent_skill_run_sh_dry_run():
    """`run system/spawn-agent --dry-run` shows the run.sh path —
    confirms the skill is wired with a run.sh, not as prompt-only."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "system/spawn-agent", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "skills/system/spawn-agent/run.sh" in r.stdout


def test_spawn_agent_run_sh_usage_on_no_args(tmp_path):
    """run.sh prints usage and exits 2 when called with no args.
    Catches an LLM that invokes the skill without supplying the
    required `name`."""
    import shutil
    from pathlib import Path

    repo_root = Path(__file__).parent.parent
    run_sh = repo_root / "src" / "tmuxllm" / "skills" / "system" / "spawn-agent" / "run.sh"
    assert run_sh.is_file()
    if shutil.which("bash") is None:
        return  # macOS has bash; skip in environments without it
    r = subprocess.run(
        ["bash", str(run_sh)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 2
    assert "Usage" in r.stderr or "usage" in r.stderr
