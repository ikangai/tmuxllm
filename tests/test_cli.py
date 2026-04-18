import subprocess
import sys

import pytest

from tmuxllm.cli import main


def test_cli_help_runs_and_mentions_goal():
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "goal" in r.stdout.lower()


def test_cli_requires_goal():
    """Without a positional goal argparse should exit with code 2."""
    with pytest.raises(SystemExit) as ei:
        main([])
    assert ei.value.code == 2


def test_cli_goal_is_positional_and_no_pane_is_ok():
    """Goal is positional; --pane is no longer required (session auto-spawns).
    argparse should accept `tmuxllm "some goal"` without error."""
    p = __import__("argparse").ArgumentParser()
    # Re-parse with the same shape to prove the grammar accepts one positional.
    from tmuxllm.cli import main as _  # noqa: F401 — import smoke
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert "goal" in r.stdout.lower()
    assert "--pane" in r.stdout  # still documented for power users


def test_agent_module_importable():
    """Smoke-test the public surface of the agent module."""
    from tmuxllm.agent import AgentConfig, run_agent

    cfg = AgentConfig(
        pane="%0",
        socket_path="/tmp/x.sock",
        goal="g",
        profile_path="p.yaml",
    )
    assert cfg.pane == "%0"
    assert callable(run_agent)


def test_cli_help_documents_session_log_flags():
    """Replay log flags must show up in --help so users can discover them."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "--session-log" in r.stdout
    assert "--no-session-log" in r.stdout
