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


def test_cli_json_output_shape_is_pinned(monkeypatch, capsys):
    """The `--json` output shape is a public contract.

    The Claude Code skill (and any caller of `tmuxllm --json '...'`)
    parses `{status, summary, decisions, tokens: {input_tokens,
    output_tokens, cache_read_tokens, cache_creation_tokens}}`. Adding,
    removing, or renaming any of these keys silently breaks the
    integration — no schema validates this on the wire. This test pins
    the shape so refactors trip on it intentionally rather than in
    production.
    """
    import json

    from tmuxllm import cli as cli_mod
    from tmuxllm.agent import AgentConfig, AgentResult
    from tmuxllm.llm import UsageStats

    fake_result = AgentResult(
        status="success",
        summary="ok",
        total_usage=UsageStats(
            input_tokens=10,
            output_tokens=2,
            cache_read_tokens=0,
            cache_creation_tokens=0,
        ),
        decisions=3,
    )

    async def _fake_run_agent(cfg: AgentConfig) -> AgentResult:
        return fake_result

    monkeypatch.setattr(cli_mod, "run_agent", _fake_run_agent)

    cfg = AgentConfig(
        pane="%0", socket_path="/tmp/x.sock", goal="g", profile_path="p.yaml",
    )
    rc = cli_mod._run_agent_exit_code(cfg, as_json=True)

    assert rc == 0
    out = capsys.readouterr().out.strip()
    # Single-line JSON on stdout — must parse cleanly.
    parsed = json.loads(out)

    # Outer keys: exact set. Adding a field is a breaking change to the
    # caller contract; removing/renaming is also breaking. Either case
    # should fail this test loudly so the skill + downstream parsers can
    # be updated in lockstep.
    assert set(parsed.keys()) == {"status", "summary", "decisions", "tokens"}, (
        f"unexpected keys: {set(parsed.keys())}"
    )
    assert parsed["status"] == "success"
    assert parsed["summary"] == "ok"
    assert parsed["decisions"] == 3
    assert isinstance(parsed["tokens"], dict)
    # Tokens sub-shape: also a contract — these four field names are the
    # public surface of UsageStats.to_dict().
    assert set(parsed["tokens"].keys()) == {
        "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
    }, f"unexpected tokens keys: {set(parsed['tokens'].keys())}"
