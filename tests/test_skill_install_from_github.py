"""The bundled install-from-github skill is discoverable and shape-correct.

Procedure-skill smoke: discovery via `tmuxllm-skill list`, dry-run path,
and the no-arg usage-error envelope. We don't exercise a real `git clone`
in unit tests — the network/auth surface is too noisy. The "all install
attempts failed" leg is exercised against a synthetic local repo by
pre-populating $WS so the clone step is short-circuited.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


def _clean_env() -> dict:
    """Env without TMUXLLM_SKILLS_DIR — mirrors test_skill_dev_env_setup."""
    return {k: v for k, v in os.environ.items() if k != "TMUXLLM_SKILLS_DIR"}


def test_install_from_github_is_discovered():
    """`tmuxllm-skill list` includes install-from-github out of the box."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )
    assert r.returncode == 0
    assert "install-from-github" in r.stdout


def test_install_from_github_dry_run():
    """`run install-from-github --dry-run` resolves to the skill's run.sh."""
    r = subprocess.run(
        [
            sys.executable,
            "-m",
            "tmuxllm.skill_cli",
            "run",
            "install-from-github",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
        env=_clean_env(),
    )
    assert r.returncode == 0
    assert "install-from-github" in r.stdout
    assert "run.sh" in r.stdout


def test_install_from_github_no_url_emits_usage_failure(tmp_path):
    """Running with no positional arg and no URL env var must produce a
    failure-shaped result.json with a usage hint, not a silent crash.
    The agent reads result.json to triage; an unparseable failure here
    would defeat the skill's whole point.
    """
    run_sh = (
        Path(__file__).parent.parent
        / "src"
        / "tmuxllm"
        / "skills"
        / "install-from-github"
        / "run.sh"
    )
    ws = tmp_path / "ws"
    env = {**os.environ, "WS": str(ws)}
    r = subprocess.run(
        ["bash", str(run_sh)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 2
    result = json.loads((ws / "result.json").read_text())
    assert result["status"] == "failure"
    assert "usage" in result["summary"].lower()
    # Canonical envelope shape — the A/B harness depends on this.
    assert result["decisions"] == 0
    assert result["tokens"] == {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }


def test_install_from_github_unparseable_repo_fails_cleanly(tmp_path):
    """A repo arg that doesn't match URL/owner-repo/host-path forms must
    produce a failure-shaped envelope with a parse-error summary, not
    invoke `git clone` on garbage."""
    run_sh = (
        Path(__file__).parent.parent
        / "src"
        / "tmuxllm"
        / "skills"
        / "install-from-github"
        / "run.sh"
    )
    ws = tmp_path / "ws"
    env = {**os.environ, "WS": str(ws)}
    r = subprocess.run(
        ["bash", str(run_sh), "this-is-not-a-repo"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 2
    result = json.loads((ws / "result.json").read_text())
    assert result["status"] == "failure"
    assert "parse" in result["summary"].lower() or "cannot" in result["summary"].lower()


def test_install_from_github_no_method_detected_against_empty_repo(tmp_path):
    """When the cloned repo has no recognised build system, the skill must
    fail with status=failure and a summary that names the listing — not
    crash, not silently succeed. Simulated by pre-populating $WS with an
    empty repo so the clone step is short-circuited.
    """
    run_sh = (
        Path(__file__).parent.parent
        / "src"
        / "tmuxllm"
        / "skills"
        / "install-from-github"
        / "run.sh"
    )
    ws = tmp_path / "ws"
    ws.mkdir()
    # Pre-create the cloned repo dir with a bare .git so the clone step
    # short-circuits but no install method is detected.
    fake_repo = ws / "stub"
    (fake_repo / ".git").mkdir(parents=True)
    (fake_repo / "README.md").write_text("nothing here\n")

    env = {**os.environ, "WS": str(ws)}
    r = subprocess.run(
        ["bash", str(run_sh), "owner/stub"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert r.returncode == 1
    result = json.loads((ws / "result.json").read_text())
    assert result["status"] == "failure"
    assert "no install method" in result["summary"].lower()
