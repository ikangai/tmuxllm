"""Structured session replay log (§8 known risk #7).

The pane's pipe-pane byte log captures what the *pane* did. It can't answer
"why did the agent decide X at time T?" because events, decisions, and
dispatch results never hit the pane. The SessionLogger writes a JSONL
companion log so post-hoc analysis and replay are possible.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tmuxllm.events import Event, Kind, Tier
from tmuxllm.llm import ToolCall
from tmuxllm.reasoner import Decision
from tmuxllm.replay import SessionLogger


def _read_records(path: Path) -> list[dict]:
    """Parse a JSONL replay log into a list of dicts."""
    with path.open("r", encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def test_session_logger_writes_jsonl(tmp_path):
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    logger.log_event(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.close()

    records = _read_records(log)
    assert len(records) == 1
    assert records[0]["type"] == "event"
    # Envelope carries a wall-clock timestamp.
    assert "ts" in records[0]
    # Event is serialised with enum values as strings (not enum reprs).
    assert records[0]["data"]["kind"] == "prompt_ready"
    assert records[0]["data"]["tier"] == "high"


def test_session_logger_logs_decisions_and_dispatch_results(tmp_path):
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    decision = Decision(
        tool_call=ToolCall(name="send_text", args={"text": "ls"}),
        reasoning_epoch=3,
    )
    logger.log_decision(decision)
    logger.log_dispatch(decision, result="executed")
    logger.close()

    records = _read_records(log)
    kinds = [r["type"] for r in records]
    assert kinds == ["decision", "dispatch"]
    assert records[0]["data"]["tool_call"]["name"] == "send_text"
    assert records[0]["data"]["tool_call"]["args"] == {"text": "ls"}
    assert records[0]["data"]["reasoning_epoch"] == 3
    assert records[1]["data"]["result"] == "executed"


def test_session_logger_file_is_private(tmp_path):
    """Session log can contain the entire event stream; keep it 0o600 even
    under a permissive umask. Security parity with pane_log."""
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.close()
    mode = log.stat().st_mode & 0o777
    assert mode == 0o600


def test_session_logger_flushes_each_record(tmp_path):
    """Records must appear on disk immediately — the whole point of a replay
    log is that it survives a crash. Buffering would defeat this."""
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    # Without closing, records should already be visible on disk.
    assert _read_records(log), "records must be flushed before close()"
    logger.close()


def test_session_logger_swallows_write_errors(tmp_path, monkeypatch):
    """Telemetry must never crash the agent. If the log file becomes
    unwritable mid-run (disk full, permissions), log calls must no-op."""
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    # Force a write failure.
    def boom(_line: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(logger._file, "write", boom)  # type: ignore[union-attr]
    # Must not raise.
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.close()


def test_session_logger_close_is_idempotent(tmp_path):
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    logger.close()
    logger.close()  # must not raise


def test_session_logger_log_after_close_is_noop(tmp_path):
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    logger.close()
    # Should not resurrect or error.
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))


def test_session_logger_creates_parent_dir(tmp_path):
    log = tmp_path / "subdir" / "session.jsonl"
    assert not log.parent.exists()
    logger = SessionLogger(path=log)
    logger.close()
    assert log.parent.exists()


def test_session_logger_disabled_path_is_noop(tmp_path):
    """A `None` path creates a disabled logger — all methods no-op, no file."""
    logger = SessionLogger(path=None)
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.log_decision(
        Decision(tool_call=ToolCall(name="observe", args={}), reasoning_epoch=0)
    )
    logger.log_dispatch(
        Decision(tool_call=ToolCall(name="observe", args={}), reasoning_epoch=0),
        result="executed",
    )
    logger.close()
    # No files created anywhere we'd mistakenly land.
    assert list(tmp_path.iterdir()) == []


def test_state_on_push_fires_for_non_noise_events():
    """AgentState.on_push must receive non-NOISE events so the SessionLogger
    can hook in at a single place rather than wrapping push() everywhere."""
    from tmuxllm.state import AgentState

    received: list[Event] = []
    state = AgentState(on_push=received.append)
    ev = Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={})
    state.push(ev)
    assert received == [ev]


def test_state_on_push_skips_noise_events():
    """NOISE events are dropped in push() before any observer sees them."""
    from tmuxllm.state import AgentState

    received: list[Event] = []
    state = AgentState(on_push=received.append)
    state.push(Event(ts=0, tier=Tier.NOISE, kind=Kind.ACTIVITY, payload={}))
    assert received == []


def test_state_on_push_errors_do_not_crash_push():
    """A misbehaving replay logger must not break the primary event loop."""
    from tmuxllm.state import AgentState

    def boom(_ev):
        raise RuntimeError("telemetry crash")

    state = AgentState(on_push=boom)
    # Should not raise.
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    # Primary bookkeeping still happens.
    assert state.epoch == 1


# --- End-to-end agent.run_agent integration ---


@pytest.mark.tmux
async def test_run_agent_writes_session_log(short_tmp, tmux_server, pane_id, monkeypatch):
    """run_agent must wire SessionLogger into AgentState + handle() so the
    log actually populates with events, decisions, and dispatch results on
    a real run — not just in isolated unit tests."""
    import json

    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.providers import list_bundled_profiles

    # Build a profile path that exists in the repo's bundled profiles.
    profile_name = next(iter(list_bundled_profiles()))

    # Stub LiteLLMClient so the test doesn't need an API key: patched-
    # LiteLLMClient immediately yields a `done` tool-call, making run_agent
    # return after exactly one decision.
    from tmuxllm import agent as agent_mod
    from tmuxllm.llm import LLMStream

    class _InstantDoneLLM:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def stream(self, *, messages, tools):
            yield {
                "type": "tool_use",
                "name": "done",
                "input": {"summary": "stub", "exit_status": "success"},
            }

    # Sanity: our stub honours the protocol.
    assert isinstance(_InstantDoneLLM(), LLMStream)
    monkeypatch.setattr(agent_mod, "LiteLLMClient", _InstantDoneLLM)

    log_path = short_tmp / "session.jsonl"
    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(short_tmp / "agent.sock"),
        goal="emit done",
        profile_path=profile_name,
        tmux_socket=tmux_server,
        session_log_path=log_path,
    )
    result = await run_agent(cfg)
    assert "success" in result

    assert log_path.exists()
    records = [json.loads(line) for line in log_path.read_text().splitlines() if line.strip()]
    types = [r["type"] for r in records]
    # At minimum, the single `done` decision + its dispatch must be there.
    assert "decision" in types
    assert "dispatch" in types
    # Session log must be 0o600 even if run under a loose umask.
    mode = log_path.stat().st_mode & 0o777
    assert mode == 0o600


@pytest.mark.tmux
async def test_run_agent_no_session_log_sentinel_disables_logging(
    short_tmp, tmux_server, pane_id, monkeypatch,
):
    """AgentConfig.session_log_path=Path(os.devnull) should disable the log
    entirely — matches the --no-session-log CLI flag's wire representation."""
    import os

    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.providers import list_bundled_profiles

    profile_name = next(iter(list_bundled_profiles()))

    from tmuxllm import agent as agent_mod

    class _InstantDoneLLM:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def stream(self, *, messages, tools):
            yield {
                "type": "tool_use",
                "name": "done",
                "input": {"summary": "stub", "exit_status": "success"},
            }

    monkeypatch.setattr(agent_mod, "LiteLLMClient", _InstantDoneLLM)

    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(short_tmp / "agent.sock"),
        goal="emit done",
        profile_path=profile_name,
        tmux_socket=tmux_server,
        session_log_path=Path(os.devnull),
    )
    # Must not raise (no fchmod on /dev/null); must not create anything.
    await run_agent(cfg)
    # short_tmp should contain only the agent socket + pane_log, not a
    # session log.
    names = {p.name for p in short_tmp.iterdir()}
    assert "session.jsonl" not in names
