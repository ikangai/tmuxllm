"""The bundled dev-env-setup skill is discoverable and end-to-end functional.

Procedure-skill smoke: scaffold a tiny synthetic Python project, run
the skill against it, assert the canonical result.json envelope shape
matches what the A/B harness expects (zero decisions, zero tokens,
status=success).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def test_dev_env_setup_is_discovered():
    """`tmuxllm-skill list` includes dev-env-setup out of the box."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "dev-env-setup" in r.stdout


def test_dev_env_setup_run_sh_dry_run():
    """`run dev-env-setup --dry-run` shows the run.sh path."""
    env = {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "dev-env-setup", "--dry-run"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 0
    assert "tmuxllm/skills/dev-env-setup/run.sh" in r.stdout


def _scaffold_tiny_project(root: Path) -> None:
    """Minimal pyproject + a single passing test."""
    (root / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=61"]\n'
        'build-backend = "setuptools.build_meta"\n'
        "[project]\n"
        'name = "tinytest"\n'
        'version = "0.0.1"\n'
        "[project.optional-dependencies]\n"
        'dev = ["pytest"]\n'
        "[tool.setuptools.packages.find]\n"
        'where = ["src"]\n',
    )
    (root / "src" / "tinytest").mkdir(parents=True)
    (root / "src" / "tinytest" / "__init__.py").write_text("")
    (root / "tests").mkdir()
    (root / "tests" / "test_smoke.py").write_text("def test_smoke(): assert 1 + 1 == 2\n")


@pytest.mark.skipif(
    shutil.which("python3") is None,
    reason="python3 not on PATH (skill needs it to seed the venv)",
)
def test_dev_env_setup_succeeds_on_tiny_project(tmp_path):
    """End-to-end: skill creates venv, installs editable, runs pytest, writes result.json."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _scaffold_tiny_project(repo)
    ws = tmp_path / "ws"

    run_sh = (
        Path(__file__).parent.parent / "src" / "tmuxllm" / "skills" / "dev-env-setup" / "run.sh"
    )
    r = subprocess.run(
        ["bash", str(run_sh)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "REPO": str(repo),
            "WS": str(ws),
        },
    )
    assert r.returncode == 0, f"run.sh failed: stderr={r.stderr}\nstdout={r.stdout}"

    result = json.loads((ws / "result.json").read_text())
    assert result["status"] == "success"
    assert result["decisions"] == 0
    assert result["tokens"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }
    assert "pytest" in result["summary"]


@pytest.mark.skipif(
    shutil.which("python3") is None,
    reason="python3 not on PATH",
)
def test_dev_env_setup_reports_failure_on_no_pyproject(tmp_path):
    """Empty target dir → status=failure with informative summary, exit 1."""
    repo = tmp_path / "empty-repo"
    repo.mkdir()
    ws = tmp_path / "ws"

    run_sh = (
        Path(__file__).parent.parent / "src" / "tmuxllm" / "skills" / "dev-env-setup" / "run.sh"
    )
    r = subprocess.run(
        ["bash", str(run_sh)],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "REPO": str(repo),
            "WS": str(ws),
        },
    )
    assert r.returncode == 1
    result = json.loads((ws / "result.json").read_text())
    assert result["status"] == "failure"
    assert "pyproject" in result["summary"].lower() or "requirements" in result["summary"].lower()
    assert result["decisions"] == 0
