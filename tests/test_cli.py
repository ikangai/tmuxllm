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
    """Without --goal argparse should exit with code 2."""
    with pytest.raises(SystemExit) as ei:
        main(["--pane", "%0"])
    assert ei.value.code == 2


def test_cli_errors_without_pane(monkeypatch, capsys):
    """With no --pane and no $TMUX_PANE, main returns 2 and prints an error."""
    monkeypatch.delenv("TMUX_PANE", raising=False)
    rc = main(["--goal", "do a thing"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "pane" in err.lower()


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
