"""Tests for the tmuxllm-skill CLI."""

from __future__ import annotations

import os
import subprocess
import sys


def test_skill_cli_help_runs():
    """`tmuxllm-skill --help` exits 0 and mentions 'skill'."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "skill" in r.stdout.lower()


def test_skill_cli_no_subcommand_errors():
    """No subcommand → argparse error (exit 2)."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 2


def test_skill_cli_list_shows_skills(tmp_path):
    """`tmuxllm-skill list` prints each skill's name and description."""
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: a demo skill\n---\n",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "demo" in r.stdout
    assert "a demo skill" in r.stdout


def test_skill_cli_list_empty(tmp_path):
    """`list` with no skills: exits 0, friendly stderr message."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "no skills" in r.stderr.lower()


def test_skill_cli_read_prints_skill_md(tmp_path):
    """`read <name>` prints the full SKILL.md (frontmatter + body)."""
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: x\n---\n# Body\nContent.",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "read", "demo"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "# Body" in r.stdout
    assert "Content" in r.stdout


def test_skill_cli_read_unknown_skill_errors(tmp_path):
    """`read missing` exits 1, prints diagnostic to stderr."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "read", "missing"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 1
    assert "missing" in r.stderr.lower()


def test_skill_cli_run_execs_run_sh(tmp_path):
    """If skill has run.sh, exec it with forwarded args."""
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---")
    (skill / "run.sh").write_text('#!/bin/bash\necho "hello $1"\n')
    (skill / "run.sh").chmod(0o755)
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "demo", "world"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "hello world" in r.stdout


def test_skill_cli_run_dry_run_prints_command_for_run_sh(tmp_path):
    """--dry-run on a run.sh skill prints the command without executing."""
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---")
    (skill / "run.sh").write_text("#!/bin/bash\necho should-not-run\n")
    (skill / "run.sh").chmod(0o755)
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "demo", "--dry-run", "arg1"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "run.sh" in r.stdout
    assert "arg1" in r.stdout
    assert "should-not-run" not in r.stdout


def test_skill_cli_run_dry_run_prints_goal_for_prompt_only_skill(tmp_path):
    """--dry-run on a prompt-only skill prints the constructed tmuxllm goal."""
    skill = tmp_path / "advisor"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: advisor\ndescription: x\n---\n# Advisor\n\nGuidance.",
    )
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "tmuxllm.skill_cli",
            "run",
            "advisor",
            "--dry-run",
            "tell me what to do",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "Guidance" in r.stdout
    assert "tell me what to do" in r.stdout


def test_skill_cli_run_unknown_skill_errors(tmp_path):
    """`run does-not-exist` exits 1, prints diagnostic to stderr."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "does-not-exist"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 1
    assert "does-not-exist" in r.stderr.lower()
