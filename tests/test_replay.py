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


def test_session_logger_decision_record_includes_usage(tmp_path):
    """When Decision.usage is set, the decision record must carry a nested
    `usage` dict. This is the schema replay consumers rely on to compute
    prompt-cache hit rate and per-session cost."""
    from tmuxllm.llm import UsageStats

    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    decision = Decision(
        tool_call=ToolCall(name="observe", args={}),
        reasoning_epoch=7,
        usage=UsageStats(
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=40,
            cache_creation_tokens=10,
        ),
    )
    logger.log_decision(decision)
    logger.close()

    rec = _read_records(log)[0]
    assert rec["type"] == "decision"
    assert rec["data"]["usage"] == {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_tokens": 40,
        "cache_creation_tokens": 10,
    }


def test_session_logger_writes_llm_call_record(tmp_path):
    """Every LLM round-trip (Reasoner stream, Compactor summariser) is
    persisted as an `llm_call` JSONL record. Keys are the public surface
    of LLMCallRecord.to_dict(); downstream cost/replay tooling depends
    on the exact schema."""
    from tmuxllm.llm import LLMCallRecord, UsageStats

    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    record = LLMCallRecord(
        ts=1234567890.0,
        component="reasoner",
        model="anthropic/claude-opus-4-7",
        elapsed_s=2.5,
        usage=UsageStats(input_tokens=100, output_tokens=20, cache_read_tokens=80),
        ok=True,
    )
    logger.log_llm_call(record)
    logger.close()

    rec = _read_records(log)[0]
    assert rec["type"] == "llm_call"
    assert rec["data"]["component"] == "reasoner"
    assert rec["data"]["model"] == "anthropic/claude-opus-4-7"
    assert rec["data"]["elapsed_s"] == 2.5
    assert rec["data"]["ok"] is True
    assert rec["data"]["usage"] == {
        "input_tokens": 100,
        "output_tokens": 20,
        "cache_read_tokens": 80,
        "cache_creation_tokens": 0,
    }
    # error key omitted on success — analyses can branch on its presence.
    assert "error" not in rec["data"]


def test_session_logger_llm_call_record_includes_error_on_failure(tmp_path):
    """Failed calls carry `ok=False` AND an `error` field with the
    exception message. The trace must show what was attempted, not just
    what succeeded."""
    from tmuxllm.llm import LLMCallRecord, UsageStats

    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    record = LLMCallRecord(
        ts=0.0,
        component="compactor",
        model="anthropic/claude-haiku-4-5",
        elapsed_s=0.1,
        usage=UsageStats(),
        ok=False,
        error="RuntimeError: 429 rate limited",
    )
    logger.log_llm_call(record)
    logger.close()

    rec = _read_records(log)[0]
    assert rec["data"]["ok"] is False
    assert rec["data"]["error"] == "RuntimeError: 429 rate limited"


def test_session_logger_decision_without_usage_omits_key(tmp_path):
    """If a decision has no usage (provider didn't report), the field is
    omitted rather than zero-filled — "no data" ≠ "zero tokens". Keeps the
    JSONL schema distinguishable for post-hoc analysis."""
    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    decision = Decision(
        tool_call=ToolCall(name="observe", args={}),
        reasoning_epoch=0,
    )
    logger.log_decision(decision)
    logger.close()

    rec = _read_records(log)[0]
    assert "usage" not in rec["data"]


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
    logger.log_decision(Decision(tool_call=ToolCall(name="observe", args={}), reasoning_epoch=0))
    logger.log_dispatch(
        Decision(tool_call=ToolCall(name="observe", args={}), reasoning_epoch=0),
        result="executed",
    )
    logger.close()
    # No files created anywhere we'd mistakenly land.
    assert list(tmp_path.iterdir()) == []


def test_session_logger_constructor_failure_falls_back_to_disabled(tmp_path, capsys):
    """Telemetry must never crash the agent — at setup OR at write time.
    If the log path is unmakeable (parent is a file not a dir, symlink,
    chmod-refusing filesystem), the constructor degrades to the disabled
    state silently (with a stderr note) rather than raising."""
    # Make the parent path a file, so mkdir(parents=True, exist_ok=True)
    # will try to create a directory whose parent is a file → FileExistsError.
    broken_parent = tmp_path / "not_a_dir"
    broken_parent.write_text("I am a file, not a directory")
    bogus_log_path = broken_parent / "session.jsonl"

    logger = SessionLogger(path=bogus_log_path)
    # Must NOT raise — falls back to disabled state.
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.close()

    # Nothing written; disabled logger has _file = None.
    assert logger._file is None
    # Helpful signal surfaced on stderr so the user knows replay is off.
    stderr = capsys.readouterr().err
    assert "session log disabled" in stderr


def test_session_logger_constructor_rejects_symlink_at_path(tmp_path, capsys):
    """Same attack vector as pane log — if an attacker pre-plants a symlink
    at the log path, O_NOFOLLOW raises; we fall back to disabled."""
    import os

    target = tmp_path / "attacker_target.txt"
    target.write_text("do not overwrite me")
    log_path = tmp_path / "session.jsonl"
    os.symlink(target, log_path)

    logger = SessionLogger(path=log_path)
    logger.log_event(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    logger.close()

    assert logger._file is None
    assert target.read_text() == "do not overwrite me"
    stderr = capsys.readouterr().err
    assert "session log disabled" in stderr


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
    """A misbehaving replay logger must not break the primary event loop.

    Uses a small-capacity bucket so a single PROMPT_READY tips it (under
    the bucket-as-content-carrier design, default capacity=10 means a
    single event of weight 2.0 doesn't tip; tests that need "single push
    advances epoch" semantics carry their own bucket fixture)."""
    from tmuxllm.state import AgentState, ShishiOdoshiBucket

    def boom(_ev):
        raise RuntimeError("telemetry crash")

    state = AgentState(
        bucket=ShishiOdoshiBucket(capacity=0.5, leak_rate=0.0),
        on_push=boom,
    )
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
    # Deterministic litellm-backed profile. The first bundled profile sorts
    # to claude-cli-sonnet, whose transport spawns the real `claude` binary
    # and bypasses the LiteLLMClient stub — a real LLM call where claude is
    # installed, FileNotFoundError where it isn't (CI).
    profile_name = "claude-opus"
    assert profile_name in list_bundled_profiles()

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
    assert result.status == "success"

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
async def test_run_agent_session_log_enabled_false_disables_logging(
    short_tmp,
    tmux_server,
    pane_id,
    monkeypatch,
):
    """AgentConfig.session_log_enabled=False must disable the log entirely —
    matches the --no-session-log CLI flag. Cleaner than a magic-path
    sentinel: the intent is explicit and can't collide with a legitimate path."""
    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.providers import list_bundled_profiles

    # Deterministic litellm-backed profile. The first bundled profile sorts
    # to claude-cli-sonnet, whose transport spawns the real `claude` binary
    # and bypasses the LiteLLMClient stub — a real LLM call where claude is
    # installed, FileNotFoundError where it isn't (CI).
    profile_name = "claude-opus"
    assert profile_name in list_bundled_profiles()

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
        session_log_enabled=False,
    )
    # Must not raise; must not create any session log file.
    await run_agent(cfg)
    names = {p.name for p in short_tmp.iterdir()}
    assert "session.jsonl" not in names


@pytest.mark.tmux
async def test_run_agent_default_log_path_respects_xdg_state_home(
    short_tmp,
    tmux_server,
    pane_id,
    monkeypatch,
):
    """XDG_STATE_HOME must override the default log location. Session logs
    aren't cache data — they contain secrets — so they belong in state,
    not in ~/.cache/. Parametric by env var so admins can point them
    elsewhere without code changes."""
    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.providers import list_bundled_profiles

    # Deterministic litellm-backed profile. The first bundled profile sorts
    # to claude-cli-sonnet, whose transport spawns the real `claude` binary
    # and bypasses the LiteLLMClient stub — a real LLM call where claude is
    # installed, FileNotFoundError where it isn't (CI).
    profile_name = "claude-opus"
    assert profile_name in list_bundled_profiles()

    xdg_state = short_tmp / "xdg_state"
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg_state))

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
        # No session_log_path → auto-generate using XDG_STATE_HOME.
    )
    await run_agent(cfg)
    tmuxllm_state = xdg_state / "tmuxllm"
    assert tmuxllm_state.exists()
    logs = list(tmuxllm_state.glob("session-*.jsonl"))
    assert len(logs) == 1, f"expected one session log, got {[p.name for p in logs]}"


# --- bucket_release records (Task 6 of bucket-as-content-carrier plan) ---


def test_session_logger_writes_bucket_release_record(tmp_path):
    """SessionLogger.log_bucket_release writes one JSONL record per call,
    schema matching BucketRelease.to_dict(). Schema pinned here so the
    tuning protocol in the plan's appendix can post-hoc parse it."""
    from tmuxllm.bucket import BucketRelease, Drip

    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    release = BucketRelease(
        cause="capacity",
        drips=(
            Drip(ts=1.0, score=1.5, kind="cmd_change", payload={"to": "ls"}),
            Drip(ts=2.0, score=2.0, kind="prompt_ready", payload={}),
        ),
        total_weight=3.5,
    )
    logger.log_bucket_release(release)
    logger.close()

    rec = _read_records(log)[0]
    assert rec["type"] == "bucket_release"
    assert rec["data"]["cause"] == "capacity"
    assert rec["data"]["total_weight"] == 3.5
    assert len(rec["data"]["drips"]) == 2
    assert rec["data"]["drips"][0]["kind"] == "cmd_change"
    assert rec["data"]["drips"][0]["score"] == 1.5


def test_session_logger_bucket_release_schema_matches_payload(tmp_path):
    """The session-log record's `data` block must equal what
    `BucketRelease.to_dict()` returns — the same shape the rich payload
    carries. Without this, the replay tooling and the LLM see different
    schemas for the same concept."""
    from tmuxllm.bucket import BucketRelease, Drip

    log = tmp_path / "session.jsonl"
    logger = SessionLogger(path=log)
    release = BucketRelease(
        cause="priority",
        drips=(Drip(ts=0.0, score=10.5, kind="pattern_match", payload={"name": "password"}),),
        total_weight=10.5,
    )
    logger.log_bucket_release(release)
    logger.close()

    rec = _read_records(log)[0]
    assert rec["data"] == release.to_dict()
