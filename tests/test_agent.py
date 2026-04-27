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
