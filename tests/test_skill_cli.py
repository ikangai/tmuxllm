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


def test_skill_cli_lists_namespaced_skill(tmp_path):
    """`list` includes a skill at <root>/<ns>/<name>/SKILL.md."""
    skill_dir = tmp_path / "system" / "author-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: system/author-skill\ndescription: bootstrap skill\n---\n",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "system/author-skill" in r.stdout
    assert "bootstrap skill" in r.stdout


def test_skill_cli_reads_namespaced_skill(tmp_path):
    """`read system/author-skill` finds the nested SKILL.md."""
    skill_dir = tmp_path / "system" / "author-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: system/author-skill\ndescription: t\n---\n# Body\n",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "read", "system/author-skill"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "system/author-skill" in r.stdout
    assert "Body" in r.stdout


def test_skill_cli_default_dirs_include_bundled():
    """Without TMUXLLM_SKILLS_DIR, the bundled `system/author-skill` is listed.

    Sanity check that the in-package skill ships and is discoverable. The
    test runs in an env without `TMUXLLM_SKILLS_DIR` to exercise the
    default `_skill_dirs()` path.
    """
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "system/author-skill" in r.stdout


def test_skill_cli_init_creates_user_and_staging_dirs(tmp_path):
    """`init` creates the user library and the staging directory under
    XDG paths, idempotently."""
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("XDG_")},
        "HOME": str(home),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
    }
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "init"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "xdg-data" / "tmuxllm" / "skills").is_dir()
    assert (tmp_path / "xdg-state" / "tmuxllm" / "skill-staging").is_dir()
    # First run reports `created`.
    assert "created" in r.stdout
    # Second run is idempotent and reports `exists`.
    r2 = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "init"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r2.returncode == 0
    assert "exists" in r2.stdout
    assert "created" not in r2.stdout


def test_skill_cli_init_project_creates_local_dir(tmp_path):
    """`init --project` creates ./.tmuxllm/skills/ in cwd."""
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "project"
    cwd.mkdir()
    # When cwd changes, an inherited relative PYTHONPATH (`src`) becomes
    # invalid. Resolve any relative PYTHONPATH entries to absolute paths
    # against the *original* cwd so the subprocess still finds tmuxllm.
    pythonpath = os.environ.get("PYTHONPATH", "")
    abs_pythonpath = os.pathsep.join(
        str(os.path.abspath(p)) if p and not os.path.isabs(p) else p
        for p in pythonpath.split(os.pathsep)
    )
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("XDG_")},
        "HOME": str(home),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "PYTHONPATH": abs_pythonpath,
    }
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "init", "--project"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd),
    )
    assert r.returncode == 0, r.stderr
    assert (cwd / ".tmuxllm" / "skills").is_dir()
    assert "project library" in r.stdout


def test_skill_cli_init_does_not_create_history_file(tmp_path):
    """`init` deliberately does not create `skill-history.jsonl` — that
    file is created lazily by the first authoring commit."""
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("XDG_")},
        "HOME": str(home),
        "XDG_DATA_HOME": str(tmp_path / "xdg-data"),
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
    }
    subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "init"],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    # The state dir exists but no skill-history.jsonl yet.
    assert (tmp_path / "xdg-state" / "tmuxllm").is_dir()
    assert not (tmp_path / "xdg-state" / "tmuxllm" / "skill-history.jsonl").exists()
