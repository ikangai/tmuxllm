"""Agent-level concerns that don't fit neatly into a lower-layer module test."""

from __future__ import annotations

import pytest

from tmuxllm.agent import _DEFAULT_SYSTEM_PROMPT


def test_default_system_prompt_warns_about_prompt_injection():
    """Pane output is under the pane's control — any program the LLM runs
    can emit text crafted to look like instructions. The default prompt
    must tell the model to treat pane content as data, not commands,
    otherwise the README §Security "enforcement list" is misleading.
    """
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    # The exact wording can drift; guard the concept by looking for signal
    # words that together prove injection defence is present.
    assert "untrusted" in prompt
    assert "instruction" in prompt
    assert "pane output" in prompt or "pane_log" in prompt or "pane content" in prompt


def test_default_system_prompt_describes_tool_usage():
    """Sanity: the anti-injection addition must not have clobbered the
    functional tool instructions."""
    for tool in ("send_text", "send_key", "send_signal", "wait", "observe", "done"):
        assert tool in _DEFAULT_SYSTEM_PROMPT, f"system prompt missing {tool}"


# --- Token-spend telemetry (Phase 1) ---


@pytest.mark.tmux
async def test_run_agent_threads_usage_through_state_log_and_stderr(
    short_tmp,
    tmux_server,
    pane_id,
    monkeypatch,
    capsys,
):
    """End-to-end token-spend telemetry: one run must populate the session
    log's decision record with usage, AND print a summary line to stderr
    that reflects state.total_usage.

    Closes the Phase-1 "token-spend telemetry" item: without this, the
    prompt-cache cut point (35c2608) ships blind — we can't tell whether
    cache_read_tokens is ever non-zero in practice.
    """
    import json

    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.llm import UsageStats

    # Pin a LiteLLM-routed profile: this test monkeypatches LiteLLMClient, so
    # the profile must not be one of the `claude-cli/...`-model profiles
    # (which route through ClaudeCLIClient and bypass the patch).
    profile_name = "claude-opus"

    from tmuxllm import agent as agent_mod

    class _UsageDoneLLM:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def stream(self, *, messages, tools):
            yield {
                "type": "tool_use",
                "name": "done",
                "input": {"summary": "ok", "exit_status": "success"},
            }
            yield {
                "type": "usage",
                "usage": UsageStats(
                    input_tokens=120,
                    output_tokens=25,
                    cache_read_tokens=80,
                ),
            }

    monkeypatch.setattr(agent_mod, "LiteLLMClient", _UsageDoneLLM)

    log_path = short_tmp / "session.jsonl"
    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(short_tmp / "agent.sock"),
        goal="emit done",
        profile_path=profile_name,
        tmux_socket=tmux_server,
        session_log_path=log_path,
    )
    await run_agent(cfg)

    # (1) SessionLogger decision record carries usage sub-dict with our numbers.
    records = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    decisions = [r for r in records if r["type"] == "decision"]
    assert decisions, "expected at least one decision record"
    assert decisions[0]["data"]["usage"] == {
        "input_tokens": 120,
        "output_tokens": 25,
        "cache_read_tokens": 80,
        "cache_creation_tokens": 0,
    }

    # (2) Stderr summary line reflects the accumulated total (single decision
    # here, so total == that decision's usage). Signal words make the
    # assertion robust to minor phrasing drift.
    stderr = capsys.readouterr().err
    assert "tokens" in stderr.lower()
    assert "120" in stderr  # input_tokens
    assert "25" in stderr  # output_tokens
    assert "80" in stderr  # cache_read_tokens


def test_default_system_prompt_explains_compressed_scrollback_marker():
    """Diff-compression replaces `scrollback` with a `<COMPRESSED: ...>`
    string when its bytes duplicate the pane_log tail. The LLM must be
    told that convention explicitly — otherwise a marker sighting looks
    like an error or adversarial injection."""
    assert "<COMPRESSED:" in _DEFAULT_SYSTEM_PROMPT
    assert "pane_log" in _DEFAULT_SYSTEM_PROMPT


def test_default_system_prompt_describes_bucket_release():
    """The new `bucket_release` payload field needs documentation in the
    system prompt — without it, the LLM treats the unfamiliar field as
    noise. Pin the key concepts: the field exists, it carries drips, it
    accompanies the snapshot rather than replacing it, and it has a
    cause discriminator."""
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    assert "bucket_release" in prompt
    assert "drips" in prompt or "drip" in prompt
    assert "cause" in prompt
    # The accompaniment-not-replacement framing is load-bearing — must
    # signal the snapshot is still ground truth.
    assert "alongside" in prompt or "current_observation" in prompt


def test_default_system_prompt_mentions_bootstrap_cause():
    """The cold-start `bucket_release.cause="bootstrap"` (empty drips,
    fresh agent) needs explicit documentation — otherwise the LLM treats
    the empty trajectory as suspicious noise on its first decision. See
    `docs/plans/2026-04-29-bucket-as-wake-gate.md` Task 3."""
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    assert "bootstrap" in prompt
    assert "fresh" in prompt or "cold-start" in prompt or "cold start" in prompt


def test_default_system_prompt_requires_planning_before_action():
    """Premature surrender (calling `done(failure)` after one `which X`
    check on an unknown tool) is a recurring failure mode. The default
    prompt must teach the agent to (1) decompose the goal up front,
    (2) identify unknowns the goal mentions, and (3) resolve them first.
    Without this, the agent discovers blockers after sunk cost.
    """
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    assert "plan" in prompt
    assert "decompose" in prompt
    assert "unknown" in prompt
    # "First" semantically — accept a couple of variants that all encode
    # the ordering invariant.
    assert any(p in prompt for p in ("resolve unknowns first", "unknowns first"))


def test_default_system_prompt_forbids_premature_install_surrender():
    """When the goal authorises installing tools, the agent must not bail
    on the first `which X` miss. The prompt must say so explicitly,
    otherwise the existing `needs_config` rule short-circuits install
    attempts that the goal explicitly licensed.
    """
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    # The override against `needs_config` for install-authorising goals.
    assert "install" in prompt
    assert "authorise" in prompt or "authoris" in prompt or "install whatever" in prompt
    # The skill name is named so the agent can pattern-match when it sees
    # a GitHub URL in the goal.
    assert "install-from-github" in prompt


# --- Wall-time + dollar-cost telemetry ---


def test_compute_cost_usd_known_model_returns_positive():
    """A priced Anthropic model with non-zero usage must yield a positive
    USD figure. Validates the LiteLLM wiring against a model we know is
    in the price table — if this regresses, structured cost reporting is
    broken even though no test against a fake stub would catch it."""
    from tmuxllm.agent import _compute_cost_usd
    from tmuxllm.llm import UsageStats

    cost = _compute_cost_usd(
        "anthropic/claude-opus-4-7",
        UsageStats(input_tokens=10000, output_tokens=500),
    )
    assert cost is not None
    assert cost > 0


def test_compute_cost_usd_returns_none_for_empty_usage():
    """Zero-token result must be `None`, not `0.0`. A real run that spent
    nothing only happens when the loop short-circuited before any LLM
    call — there is no meaningful price to report."""
    from tmuxllm.agent import _compute_cost_usd
    from tmuxllm.llm import UsageStats

    assert _compute_cost_usd("anthropic/claude-opus-4-7", UsageStats()) is None


def test_compute_cost_usd_returns_none_for_claude_cli():
    """`claude-cli/<alias>` profiles bill against a flat-rate OAuth
    subscription, not per-token. Synthesising an API-rate cost from the
    token counts would mislead users about their actual spend."""
    from tmuxllm.agent import _compute_cost_usd
    from tmuxllm.llm import UsageStats

    assert (
        _compute_cost_usd(
            "claude-cli/sonnet",
            UsageStats(input_tokens=10000, output_tokens=500),
        )
        is None
    )


def test_compute_cost_usd_returns_none_for_unpriced_model():
    """Local providers (Ollama, lmstudio) aren't in LiteLLM's price table.
    LiteLLM returns 0.0 silently in that case; the helper must recognise
    that as 'unknown' and report None so the JSON field carries `null`."""
    from tmuxllm.agent import _compute_cost_usd
    from tmuxllm.llm import UsageStats

    assert (
        _compute_cost_usd(
            "ollama/qwen3:0.6b",
            UsageStats(input_tokens=1000, output_tokens=100),
        )
        is None
    )


def test_compute_cost_usd_swallows_litellm_errors(monkeypatch):
    """Cost calc is best-effort telemetry — if LiteLLM blows up (bad
    model name, version-skew on its API surface, network probe), the
    agent loop must not crash. The helper must return None and let the
    rest of the run report tokens + elapsed."""
    import litellm

    from tmuxllm.agent import _compute_cost_usd
    from tmuxllm.llm import UsageStats

    def _raise(*args, **kwargs):
        raise RuntimeError("litellm exploded")

    monkeypatch.setattr(litellm, "cost_per_token", _raise)
    assert (
        _compute_cost_usd("anthropic/claude-opus-4-7", UsageStats(input_tokens=1, output_tokens=1))
        is None
    )


def test_agent_result_str_unchanged_for_legacy_callers():
    """`str(result)` is a public contract — e2e tests, persistent-supervisor
    output, and shell wrappers all parse the `"<status>: <summary>"` line.
    Adding new fields to AgentResult must not change this surface."""
    from tmuxllm.agent import AgentResult
    from tmuxllm.llm import UsageStats

    r = AgentResult(
        status="success",
        summary="done",
        total_usage=UsageStats(input_tokens=5, output_tokens=1),
        decisions=1,
        elapsed_s=42.0,
        cost_usd=0.01,
    )
    assert str(r) == "success: done"


def test_emit_token_summary_includes_elapsed_and_cost(capsys):
    """The stderr one-liner must surface elapsed and cost when present.
    Users read this line to gauge spend on every run; if it only shows
    tokens, they have no signal for wall time or dollars."""
    from tmuxllm.agent import _emit_token_summary
    from tmuxllm.llm import UsageStats

    _emit_token_summary(
        UsageStats(input_tokens=100, output_tokens=20),
        elapsed_s=12.5,
        cost_usd=0.0042,
    )
    err = capsys.readouterr().err
    assert "tokens:" in err
    assert "elapsed=12.5s" in err
    assert "cost=$0.0042" in err


def test_emit_token_summary_omits_cost_when_unpriced(capsys):
    """Unpriced model → no `cost=$...` token in the line. Showing
    `cost=$0.0000` for a free local model would be misleading; omitting
    the field carries the right negative signal."""
    from tmuxllm.agent import _emit_token_summary
    from tmuxllm.llm import UsageStats

    _emit_token_summary(
        UsageStats(input_tokens=100, output_tokens=20),
        elapsed_s=3.0,
        cost_usd=None,
    )
    err = capsys.readouterr().err
    assert "tokens:" in err
    assert "elapsed=3.0s" in err
    assert "cost=" not in err


def test_emit_token_summary_noop_when_no_usage_and_no_elapsed(capsys):
    """Pure-stub tests with neither tokens nor elapsed must produce no
    output — callers that pipe stderr to a buffer (or expect empty) must
    not see misleading all-zeros lines."""
    from tmuxllm.agent import _emit_token_summary
    from tmuxllm.llm import UsageStats

    _emit_token_summary(UsageStats(), elapsed_s=0.0, cost_usd=None)
    assert capsys.readouterr().err == ""


def test_default_system_prompt_biases_toward_shell_native_ipc():
    """Multi-agent or IPC-using goals (two tmuxllm processes coordinating
    via shared filesystem) must bias the LLM toward shell-callable
    primitives — FIFOs, files, signals, socat-bridged sockets — rather
    than wrapper-only primitives (POSIX MQ, shared memory, mmap,
    semaphores) that smuggle a library into the "shell is the tool"
    model. See CLAUDE.md §Multi-agent IPC patterns."""
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    # Canonical shell-native primitive must be named so the LLM can
    # pattern-match when it sees a coordination goal.
    assert any(p in prompt for p in ("mkfifo", "fifo", "named pipe"))
    # At least one wrapper-only family flagged as discouraged so the LLM
    # knows the partition, not just the preferred half.
    assert any(
        p in prompt
        for p in (
            "posix mq",
            "message queue",
            "shared memory",
            "mmap",
            "semaphore",
        )
    )
