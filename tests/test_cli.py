import os
import subprocess
import sys
from pathlib import Path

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
    output_tokens, cache_read_tokens, cache_creation_tokens}, elapsed_s,
    cost_usd}`. Adding, removing, or renaming any of these keys silently
    breaks the integration — no schema validates this on the wire. This
    test pins the shape so refactors trip on it intentionally rather
    than in production.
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
        elapsed_s=12.345,
        cost_usd=0.001234,
    )

    async def _fake_run_agent(cfg: AgentConfig) -> AgentResult:
        return fake_result

    monkeypatch.setattr(cli_mod, "run_agent", _fake_run_agent)

    cfg = AgentConfig(
        pane="%0",
        socket_path="/tmp/x.sock",
        goal="g",
        profile_path="p.yaml",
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
    assert set(parsed.keys()) == {
        "status",
        "summary",
        "decisions",
        "tokens",
        "elapsed_s",
        "cost_usd",
    }, f"unexpected keys: {set(parsed.keys())}"
    assert parsed["status"] == "success"
    assert parsed["summary"] == "ok"
    assert parsed["decisions"] == 3
    assert isinstance(parsed["tokens"], dict)
    # Tokens sub-shape: also a contract — these four field names are the
    # public surface of UsageStats.to_dict().
    assert set(parsed["tokens"].keys()) == {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
    }, f"unexpected tokens keys: {set(parsed['tokens'].keys())}"
    # elapsed_s is rounded to ms; cost_usd is rounded to a microdollar.
    assert parsed["elapsed_s"] == 12.345
    assert parsed["cost_usd"] == 0.001234


def test_cli_json_output_cost_usd_is_null_when_unpriced(monkeypatch, capsys):
    """`cost_usd: null` is the contract for unpriced models (local Ollama,
    claude-cli/... subscription billing). The JSON must emit `null`, not
    omit the field, so structured callers can branch on `cost is None`
    without key-existence checks."""
    import json

    from tmuxllm import cli as cli_mod
    from tmuxllm.agent import AgentConfig, AgentResult
    from tmuxllm.llm import UsageStats

    fake_result = AgentResult(
        status="success",
        summary="ok",
        total_usage=UsageStats(input_tokens=5, output_tokens=1),
        decisions=1,
        elapsed_s=0.5,
        cost_usd=None,
    )

    async def _fake_run_agent(cfg: AgentConfig) -> AgentResult:
        return fake_result

    monkeypatch.setattr(cli_mod, "run_agent", _fake_run_agent)
    cfg = AgentConfig(pane="%0", socket_path="/tmp/x.sock", goal="g", profile_path="p.yaml")
    cli_mod._run_agent_exit_code(cfg, as_json=True)

    parsed = json.loads(capsys.readouterr().out.strip())
    assert "cost_usd" in parsed
    assert parsed["cost_usd"] is None


def test_cli_help_documents_no_dispatch_flag():
    """--no-dispatch must appear in --help so users can discover the opt-out."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "--no-dispatch" in r.stdout


def _make_skill_dir(tmp_path, name: str, description: str) -> str:
    """Build a single bundled skill on disk for TMUXLLM_SKILLS_DIR isolation."""
    d = tmp_path / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n\nbody\n")
    return str(tmp_path / "skills")


def test_cli_dispatches_to_matching_skill(tmp_path, monkeypatch, capsys):
    """When the goal strongly matches a skill, cli.main shells out to
    `tmuxllm-skill run <name>` and returns its exit code, never touching
    the agent loop or tmux."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)

        class R:
            returncode = 99

        return R()

    monkeypatch.setattr(cli_mod.subprocess, "run", fake_run)

    rc = cli_mod.main(["audit recent commits for tests"])
    assert rc == 99, "dispatch path should propagate skill_cli's exit code"
    assert calls == [["tmuxllm-skill", "run", "audit-tests"]]
    err = capsys.readouterr().err
    assert "dispatching to skill 'audit-tests'" in err


def test_cli_no_dispatch_flag_skips_routing(tmp_path, monkeypatch):
    """--no-dispatch must force fresh-agent execution even on a strong match."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    # If dispatch were ever entered, this would record the call. After the
    # dispatch check, cli.main hits _spawn_session — we stop it there with
    # FileNotFoundError so we don't actually touch tmux. Return code 2 from
    # that path proves we're past the dispatch block.
    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["--no-dispatch", "audit recent commits for tests"])
    assert rc == 2, "should reach fresh-agent path (which hits our sentinel)"


def test_cli_json_flag_auto_skips_dispatch(tmp_path, monkeypatch):
    """--json suggests a structured caller; auto-skip dispatch so the
    caller's expected output shape isn't replaced by a subprocess's."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["--json", "audit recent commits for tests"])
    assert rc == 2


def test_cli_skill_shim_proxies_to_skill_cli(tmp_path, monkeypatch, capsys):
    """`tmuxllm skill <verb> ...` must dispatch to tmuxllm-skill's main
    with verb + args, returning its exit code. Lets users remember one
    binary for both surfaces."""
    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    from tmuxllm.cli import main

    rc = main(["skill", "list"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "audit-tests" in out


def test_cli_skill_shim_passes_through_help(tmp_path, monkeypatch, capsys):
    """`tmuxllm skill --help` must surface tmuxllm-skill's help, not
    tmuxllm's. The shim is transparent."""
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", str(tmp_path))

    from tmuxllm.cli import main

    with pytest.raises(SystemExit) as ei:
        main(["skill", "--help"])
    assert ei.value.code == 0
    out = capsys.readouterr().out
    # tmuxllm-skill's help mentions its verbs.
    assert "list" in out
    assert "run" in out


def test_cli_routes_to_root_agent_when_alive(tmp_path, monkeypatch, capsys):
    """Phase 5 piece 4: when a persistent agent named 'root' is alive
    AND no skill matches the goal, cli.main shells out to
    `tmuxllm send root <goal> --wait` instead of spawning a fresh
    ephemeral agent."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(
        tmp_path,
        "audit-tests",
        "Audit recent commits for missing tests",
    )
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    # Stub is_supervisor_alive so 'root' appears alive without us
    # actually spawning a supervisor.
    from tmuxllm import persistent as p_mod

    monkeypatch.setattr(p_mod, "is_supervisor_alive", lambda n: n == "root")

    calls = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)

        class R:
            returncode = 42

        return R()

    monkeypatch.setattr(cli_mod.subprocess, "run", fake_run)

    rc = cli_mod.main(["deploy the new pipeline"])
    assert rc == 42, "should propagate the send-wait exit code"
    # The call must be the root-routing one, not a dispatch-to-skill one.
    assert calls == [["tmuxllm", "send", "root", "deploy the new pipeline", "--wait"]]
    err = capsys.readouterr().err
    assert "routing via root agent" in err


def test_cli_no_root_agent_falls_through_to_ephemeral(tmp_path, monkeypatch):
    """Without a live root, the existing ephemeral-agent path runs.
    Backward-compat: nothing changes for users who haven't spawned root."""
    from tmuxllm import cli as cli_mod
    from tmuxllm import persistent as p_mod

    skills_dir = _make_skill_dir(tmp_path, "x", "x desc")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    # Root is dead.
    monkeypatch.setattr(p_mod, "is_supervisor_alive", lambda _n: False)

    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["something unmatched"])
    assert rc == 2, "should reach ephemeral path (which hits our sentinel)"


def test_cli_no_dispatch_also_skips_root_routing(tmp_path, monkeypatch):
    """--no-dispatch must also bypass root-routing — its purpose is
    'force fresh ephemeral execution', and a long-running root agent
    isn't ephemeral."""
    from tmuxllm import cli as cli_mod
    from tmuxllm import persistent as p_mod

    skills_dir = _make_skill_dir(tmp_path, "x", "x desc")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(p_mod, "is_supervisor_alive", lambda n: n == "root")

    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["--no-dispatch", "something"])
    assert rc == 2, "should reach ephemeral path despite root being alive"


def test_cli_json_also_skips_root_routing(tmp_path, monkeypatch):
    """--json suggests a structured caller; root-routing emits a
    different envelope shape than --json's contract. Auto-skip so
    callers get predictable output."""
    from tmuxllm import cli as cli_mod
    from tmuxllm import persistent as p_mod

    skills_dir = _make_skill_dir(tmp_path, "x", "x desc")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    monkeypatch.setattr(p_mod, "is_supervisor_alive", lambda n: n == "root")

    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["--json", "something"])
    assert rc == 2


def test_cli_no_match_falls_through_to_agent(tmp_path, monkeypatch):
    """A goal that doesn't match any skill must fall through to the
    fresh-agent path, not silently no-op."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)

    def fake_spawn(_cwd):
        raise FileNotFoundError("tmux missing — sentinel")

    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)

    rc = cli_mod.main(["deploy the new pipeline immediately"])
    assert rc == 2, "no-match goal should reach the agent path"


def test_load_agents_md_prefers_project_over_user_over_bundled(tmp_path, monkeypatch):
    """Precedence: ./AGENTS.md > $XDG_CONFIG_HOME/tmuxllm/AGENTS.md > bundled."""
    from tmuxllm.cli import _load_agents_md

    # Bundled is the package's src/tmuxllm/AGENTS.md — exists by default.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    bundled = _load_agents_md()
    assert "tmuxllm root agent" in bundled, "bundled default should be loaded as fallback"

    # User override beats bundled.
    user_dir = tmp_path / "xdg" / "tmuxllm"
    user_dir.mkdir(parents=True)
    (user_dir / "AGENTS.md").write_text("USER OVERRIDE")
    assert _load_agents_md() == "USER OVERRIDE"

    # Project override beats user.
    (tmp_path / "AGENTS.md").write_text("PROJECT OVERRIDE")
    assert _load_agents_md() == "PROJECT OVERRIDE"


def test_skill_inventory_renders_one_line_per_skill():
    from tmuxllm.cli import _skill_inventory
    from tmuxllm.skills import SkillSpec

    skills = [
        SkillSpec(name="b-skill", description="Beta description", path=Path("/x"), body=""),
        SkillSpec(name="a-skill", description="Alpha description", path=Path("/y"), body=""),
    ]
    rendered = _skill_inventory(skills)
    # Sorted by name for determinism — "a-skill" first.
    assert rendered.index("a-skill") < rendered.index("b-skill")
    assert "Alpha description" in rendered
    assert "Beta description" in rendered


def test_skill_inventory_empty_for_no_skills():
    from tmuxllm.cli import _skill_inventory

    assert _skill_inventory([]) == ""


def test_compose_root_agent_prompt_includes_default_and_agents_md_and_inventory(
    tmp_path, monkeypatch
):
    """Composed prompt: default system prompt + AGENTS.md + skill inventory."""
    from tmuxllm.cli import _compose_root_agent_prompt
    from tmuxllm.skills import SkillSpec

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "AGENTS.md").write_text("PROJECT-AGENTS-MARKER")

    skills = [
        SkillSpec(name="my-skill", description="My desc", path=Path("/x"), body=""),
    ]
    prompt = _compose_root_agent_prompt(skills)
    # Default system prompt content (send_text mention is a stable marker).
    assert "send_text" in prompt
    # AGENTS.md content.
    assert "PROJECT-AGENTS-MARKER" in prompt
    # Skill inventory.
    assert "my-skill" in prompt
    assert "My desc" in prompt


def test_heartbeat_disabled_when_stderr_not_tty(monkeypatch):
    """The heartbeat uses CR-rewrite tricks that produce garbage in
    non-TTY output (logs, pipes). Must auto-disable in those modes."""
    from tmuxllm.cli import _Heartbeat

    # Pytest captures stderr → not a TTY → heartbeat should self-disable.
    hb = _Heartbeat()
    assert hb._enabled is False
    # event/stop on a disabled heartbeat must be no-ops, not crashes.
    hb.event()
    hb.stop()


def test_heartbeat_event_clears_active_line(monkeypatch, capsys):
    """When the heartbeat has printed a thinking-line, event() must
    erase it (CR + ESC[K) before the next decision lands so the
    `→ <decision>` line isn't appended after the heartbeat text."""
    from tmuxllm.cli import _Heartbeat

    # Pretend stderr is a TTY by force-enabling.
    hb = _Heartbeat()
    hb._enabled = True
    # Simulate the loop having printed a heartbeat already.
    hb._line_active = True

    hb.event()
    err = capsys.readouterr().err
    # CR + ESC[K is the line-clear sequence.
    assert "\r\x1b[K" in err
    assert hb._line_active is False


def test_load_agents_md_persona_override_wins(tmp_path, monkeypatch):
    """Phase 5: when an explicit persona path is supplied, it replaces
    the project / user / bundled lookup. Used by the supervisor to
    thread <agent-dir>/AGENTS.md into a specialist agent's system prompt."""
    from tmuxllm.cli import _load_agents_md

    # Set up the precedence chain so we can prove the override beats it.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "AGENTS.md").write_text("PROJECT")
    user_dir = tmp_path / "xdg" / "tmuxllm"
    user_dir.mkdir(parents=True)
    (user_dir / "AGENTS.md").write_text("USER")

    persona = tmp_path / "specialist-persona.md"
    persona.write_text("SPECIALIST-MARKER")

    assert _load_agents_md(persona) == "SPECIALIST-MARKER"
    # Without the override, project wins (existing behaviour).
    assert _load_agents_md() == "PROJECT"


def test_load_agents_md_persona_override_missing_file_falls_through(tmp_path, monkeypatch):
    """If the persona path is supplied but the file doesn't exist
    (caller bug), fall through to the normal precedence rather than
    return empty — empty would silently strip the AGENTS.md from the
    composed prompt."""
    from tmuxllm.cli import _load_agents_md

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "AGENTS.md").write_text("PROJECT-FALLBACK")

    assert _load_agents_md(tmp_path / "nope.md") == "PROJECT-FALLBACK"


def test_cli_agent_persona_file_threads_through_to_system_prompt(tmp_path, monkeypatch):
    """End-to-end: --agent-persona-file PATH is read by the CLI and
    threaded into the AgentConfig.system_prompt that the agent sees."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.agent import AgentConfig, AgentResult
    from tmuxllm.llm import UsageStats

    skills_dir = _make_skill_dir(tmp_path, "x", "x desc")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    persona = tmp_path / "agent-persona.md"
    persona.write_text("SPECIALIST-PERSONA-TOKEN")

    captured: dict = {}

    async def _fake_run(cfg: AgentConfig) -> AgentResult:
        captured["system_prompt"] = cfg.system_prompt
        return AgentResult(
            status="success",
            summary="ok",
            total_usage=UsageStats(0, 0, 0, 0),
            decisions=0,
        )

    def fake_spawn(_cwd):
        return ("dummy-socket", "%0")

    def fake_kill(*_args, **_kwargs):
        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(cli_mod, "run_agent", _fake_run)
    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)
    monkeypatch.setattr(cli_mod.subprocess, "run", fake_kill)

    rc = cli_mod.main(
        [
            "--no-dispatch",
            "--agent-persona-file",
            str(persona),
            "do something",
        ]
    )
    assert rc == 0

    sp = captured["system_prompt"]
    assert "SPECIALIST-PERSONA-TOKEN" in sp
    # The bundled root-agent persona must NOT be in there — the override
    # replaces it; specialists have their own persona.
    assert "tmuxllm root agent" not in sp


def test_cli_agent_persona_file_missing_path_fails_fast(tmp_path, monkeypatch, capsys):
    """A typo'd or vanished --agent-persona-file path must not silently fall
    back to project/user/bundled AGENTS.md — the caller asked for that file
    specifically. Mirrors `tmuxllm spawn --persona-file`'s validation."""
    from tmuxllm import cli as cli_mod

    skills_dir = _make_skill_dir(tmp_path, "x", "x desc")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    missing = tmp_path / "does-not-exist.md"

    rc = cli_mod.main(
        [
            "--no-dispatch",
            "--agent-persona-file",
            str(missing),
            "anything",
        ]
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "--agent-persona-file" in err
    assert str(missing) in err


def test_cli_help_documents_agent_persona_file_flag():
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "--agent-persona-file" in r.stdout


def test_cli_passes_composed_system_prompt_to_agent(tmp_path, monkeypatch):
    """End-to-end: cli.main should compose root_system_prompt with
    AGENTS.md + skills and hand it to AgentConfig.system_prompt."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.agent import AgentConfig, AgentResult
    from tmuxllm.llm import UsageStats

    skills_dir = _make_skill_dir(tmp_path, "audit-tests", "Audit recent commits for missing tests")
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", skills_dir)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # Stand up a project-level AGENTS.md so we can assert its content
    # threaded through to the AgentConfig.
    (tmp_path / "AGENTS.md").write_text("ROOT-AGENT-MARKER-789")

    captured: dict = {}

    async def _fake_run(cfg: AgentConfig) -> AgentResult:
        captured["system_prompt"] = cfg.system_prompt
        return AgentResult(
            status="success",
            summary="ok",
            total_usage=UsageStats(0, 0, 0, 0),
            decisions=0,
        )

    # Spawn helper would touch tmux — short-circuit it.
    def fake_spawn(_cwd):
        return ("dummy-socket", "%0")

    def fake_kill(*_args, **_kwargs):
        class R:
            returncode = 0

        return R()

    monkeypatch.setattr(cli_mod, "run_agent", _fake_run)
    monkeypatch.setattr(cli_mod, "_spawn_session", fake_spawn)
    monkeypatch.setattr(cli_mod.subprocess, "run", fake_kill)

    rc = cli_mod.main(["--no-dispatch", "do something unrelated"])
    assert rc == 0

    sp = captured["system_prompt"]
    assert "ROOT-AGENT-MARKER-789" in sp, "AGENTS.md content must be in the system prompt"
    assert "audit-tests" in sp, "skill inventory must be in the system prompt"
    assert "send_text" in sp, "default system prompt must still be the base"


# --- _LLMCallTracer + --trace flag ---


def test_llm_call_tracer_prints_per_call_line(capsys):
    """Each call to the tracer prints one stderr line with component,
    model, token counts, elapsed, and (when known) cost. Live output
    matters because long runs accumulate spend silently otherwise."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.llm import LLMCallRecord, UsageStats

    tracer = cli_mod._LLMCallTracer()
    tracer(
        LLMCallRecord(
            ts=0.0,
            component="reasoner",
            model="anthropic/claude-opus-4-7",
            elapsed_s=4.2,
            usage=UsageStats(input_tokens=12345, output_tokens=42, cache_read_tokens=8000),
            ok=True,
        )
    )
    err = capsys.readouterr().err
    assert "[trace]" in err
    assert "reasoner" in err
    assert "anthropic/claude-opus-4-7" in err
    assert "in=12345" in err
    assert "out=42" in err
    assert "cache_read=8000" in err
    assert "elapsed=4.2s" in err
    # Opus 4.7 is in LiteLLM's price table → cost printed.
    assert "cost=$" in err


def test_llm_call_tracer_omits_cost_for_unpriced_model(capsys):
    """Local models (Ollama) aren't in LiteLLM's price table — the line
    must show tokens + elapsed but no `cost=$...` token."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.llm import LLMCallRecord, UsageStats

    tracer = cli_mod._LLMCallTracer()
    tracer(
        LLMCallRecord(
            ts=0.0,
            component="reasoner",
            model="ollama/qwen3:0.6b",
            elapsed_s=1.0,
            usage=UsageStats(input_tokens=100, output_tokens=20),
            ok=True,
        )
    )
    err = capsys.readouterr().err
    assert "[trace]" in err
    assert "ollama/qwen3:0.6b" in err
    assert "cost=" not in err


def test_llm_call_tracer_marks_failed_calls(capsys):
    """A failed call's stderr line must surface the error so the user
    knows the trace is incomplete by their own measure."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.llm import LLMCallRecord, UsageStats

    tracer = cli_mod._LLMCallTracer()
    tracer(
        LLMCallRecord(
            ts=0.0,
            component="reasoner",
            model="anthropic/claude-opus-4-7",
            elapsed_s=0.2,
            usage=UsageStats(),
            ok=False,
            error="RuntimeError: provider boom",
        )
    )
    err = capsys.readouterr().err
    assert "ERROR=" in err
    assert "provider boom" in err


def test_llm_call_tracer_breakdown_groups_by_component_and_model(capsys):
    """The end-of-run table groups per (component, model) and totals
    calls + tokens + elapsed + cost. This is the load-bearing output for
    deciding which component to swap to a cheaper model."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.llm import LLMCallRecord, UsageStats

    tracer = cli_mod._LLMCallTracer()
    # Two reasoner calls + one compactor call.
    for _ in range(2):
        tracer(
            LLMCallRecord(
                ts=0.0,
                component="reasoner",
                model="anthropic/claude-opus-4-7",
                elapsed_s=4.0,
                usage=UsageStats(input_tokens=10000, output_tokens=200, cache_read_tokens=8000),
                ok=True,
            )
        )
    tracer(
        LLMCallRecord(
            ts=0.0,
            component="compactor",
            model="anthropic/claude-haiku-4-5",
            elapsed_s=0.5,
            usage=UsageStats(input_tokens=2000, output_tokens=100),
            ok=True,
        )
    )
    capsys.readouterr()  # drop the per-call lines

    tracer.emit_breakdown()
    err = capsys.readouterr().err
    assert "trace summary:" in err
    assert "reasoner" in err
    assert "compactor" in err
    assert "anthropic/claude-opus-4-7" in err
    assert "anthropic/claude-haiku-4-5" in err
    # Total row carries the cumulative call count (2 + 1 = 3).
    lines = err.splitlines()
    total_line = next(line for line in lines if " total " in line)
    assert " 3 " in total_line  # calls column


def test_llm_call_tracer_breakdown_no_records_is_silent(capsys):
    """No records → no breakdown output. Avoids a misleading empty table
    when the trace is enabled but the run terminated before any LLM call."""
    from tmuxllm import cli as cli_mod

    tracer = cli_mod._LLMCallTracer()
    tracer.emit_breakdown()
    assert capsys.readouterr().err == ""


def test_llm_call_tracer_breakdown_marks_unpriced_with_asterisk(capsys):
    """When at least one row contains an unpriced call, the cost column
    gets a `*` annotation and a footnote explains the partial coverage.
    Users on local-model setups need to know the figure is a lower bound."""
    from tmuxllm import cli as cli_mod
    from tmuxllm.llm import LLMCallRecord, UsageStats

    tracer = cli_mod._LLMCallTracer()
    tracer(
        LLMCallRecord(
            ts=0.0,
            component="reasoner",
            model="ollama/qwen3:0.6b",
            elapsed_s=1.0,
            usage=UsageStats(input_tokens=100, output_tokens=20),
            ok=True,
        )
    )
    capsys.readouterr()  # drop per-call line

    tracer.emit_breakdown()
    err = capsys.readouterr().err
    assert "n/a" in err or "*" in err
    assert "cost partial" in err


def test_cli_help_documents_trace_flag():
    """--trace must appear in --help so users discover the cost-attribution
    surface without having to read source."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "--trace" in r.stdout
    assert "breakdown" in r.stdout.lower() or "per-llm-call" in r.stdout.lower()


# --- _load_dotenv ---
#
# Loads project-local .env into os.environ before main() reads any keys, so
# the project's `.env` (typical layout) becomes authoritative without the
# user having to source it manually or set a global shell export.


def test_load_dotenv_reads_keys_from_env_file(tmp_path, monkeypatch):
    """A .env in CWD with KEY=VALUE lines lands in os.environ."""
    from tmuxllm.cli import _load_dotenv

    (tmp_path / ".env").write_text("FOO_KEY_FROM_DOTENV=hello\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FOO_KEY_FROM_DOTENV", raising=False)
    _load_dotenv()
    assert os.environ.get("FOO_KEY_FROM_DOTENV") == "hello"


def test_load_dotenv_does_not_override_existing_shell_env(tmp_path, monkeypatch):
    """setdefault semantics — explicitly exported shell vars win over .env.
    Lets a user one-off override the project's .env without editing it."""
    from tmuxllm.cli import _load_dotenv

    (tmp_path / ".env").write_text("BAR_KEY_FROM_DOTENV=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BAR_KEY_FROM_DOTENV", "from-shell")
    _load_dotenv()
    assert os.environ.get("BAR_KEY_FROM_DOTENV") == "from-shell"


def test_load_dotenv_walks_up_to_parent_dirs(tmp_path, monkeypatch):
    """Run from a subdir; the .env at the project root still gets found.
    Mirrors `python-dotenv`'s `find_dotenv()` semantics."""
    from tmuxllm.cli import _load_dotenv

    (tmp_path / ".env").write_text("BAZ_KEY_FROM_DOTENV=parent\n")
    sub = tmp_path / "sub" / "deeper"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.delenv("BAZ_KEY_FROM_DOTENV", raising=False)
    _load_dotenv()
    assert os.environ.get("BAZ_KEY_FROM_DOTENV") == "parent"


def test_load_dotenv_skips_comments_and_blanks_strips_quotes(tmp_path, monkeypatch):
    """Standard dotenv niceties: # comments, blank lines, surrounding
    single/double quotes. Anything fancier (multi-line, escapes,
    substitution) is out of scope."""
    from tmuxllm.cli import _load_dotenv

    (tmp_path / ".env").write_text(
        "# this is a comment\n"
        "\n"
        'QUOTED_DOUBLE_FROM_DOTENV="with spaces"\n'
        "QUOTED_SINGLE_FROM_DOTENV='also spaced'\n"
        "PLAIN_FROM_DOTENV=plain\n"
        "  # indented comment\n"
    )
    monkeypatch.chdir(tmp_path)
    for k in (
        "QUOTED_DOUBLE_FROM_DOTENV",
        "QUOTED_SINGLE_FROM_DOTENV",
        "PLAIN_FROM_DOTENV",
    ):
        monkeypatch.delenv(k, raising=False)
    _load_dotenv()
    assert os.environ.get("QUOTED_DOUBLE_FROM_DOTENV") == "with spaces"
    assert os.environ.get("QUOTED_SINGLE_FROM_DOTENV") == "also spaced"
    assert os.environ.get("PLAIN_FROM_DOTENV") == "plain"


def test_load_dotenv_no_op_when_no_env_file(tmp_path, monkeypatch):
    """Missing .env is the common case — no error, no warning."""
    from tmuxllm.cli import _load_dotenv

    monkeypatch.chdir(tmp_path)
    # Should not raise.
    _load_dotenv()
