"""Tests for tmuxllm.persistent_supervisor — the loop that processes
inbox tasks against a persistent agent.

The default task runner shells out to tmuxllm; these tests use a fake
runner so we don't touch tmux or the LLM. Real tmux integration lives
in the CLI tests."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

from tmuxllm import persistent as p
from tmuxllm import persistent_supervisor as ps


@pytest.fixture
def runtime_dir(tmp_path, monkeypatch):
    """Per-test agent root so concurrent tests don't collide."""
    rd = tmp_path / "runtime"
    rd.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rd))
    return rd


@pytest.fixture
def agent_alpha(runtime_dir):
    """Set up agent dir + inbox FIFO so supervise() can run."""
    p.agent_dir("alpha").mkdir(parents=True)
    p.inbox_dir("alpha").mkdir(parents=True)
    p.outbox_dir("alpha").mkdir(parents=True)
    os.mkfifo(str(p.inbox_fifo("alpha")))
    return "alpha"


def _record_runner():
    """Test helper: a runner that records its invocations and returns
    a deterministic success envelope. Returns (runner_fn, calls_list)."""
    calls: list[p.TaskEnvelope] = []

    def runner(_name: str, task: p.TaskEnvelope) -> dict:
        calls.append(task)
        return {
            "status": "success",
            "summary": f"processed: {task.goal}",
            "decisions": 1,
            "tokens": {
                "input_tokens": 10,
                "output_tokens": 1,
                "cache_read_tokens": 0,
                "cache_creation_tokens": 0,
            },
        }

    return runner, calls


def test_supervise_processes_pending_tasks_at_startup(agent_alpha):
    """Tasks that landed before the supervisor came up must still get
    picked up — the loop drains pending before its first FIFO read."""
    runner, calls = _record_runner()

    # Pre-seed two tasks in the inbox.
    t1 = p.TaskEnvelope(id="20260427T100000-aaa", goal="task one", created_at=1.0)
    t2 = p.TaskEnvelope(id="20260427T100001-bbb", goal="task two", created_at=2.0)
    p.write_task(agent_alpha, t1)
    p.write_task(agent_alpha, t2)

    # Run the loop in a thread; signal it to wake up so it advances
    # past the FIFO read and shuts down via max_iterations=0 (the
    # initial drain still runs even with 0 iterations because the
    # drain happens BEFORE the loop).
    n = ps.supervise(agent_alpha, runner=runner, max_iterations=0, setup_signals=False)
    assert n == 2
    assert {c.id for c in calls} == {t1.id, t2.id}

    # Outbox has the corresponding results.
    assert (p.outbox_dir(agent_alpha) / f"{t1.id}.json").is_file()
    assert (p.outbox_dir(agent_alpha) / f"{t2.id}.json").is_file()

    # Inbox is empty — processed envelopes are removed only after
    # the matching outbox entry is durable.
    assert list(p.inbox_dir(agent_alpha).iterdir()) == []


def test_supervise_responds_to_fifo_signal(agent_alpha):
    """A task that arrives mid-loop is processed after the producer
    signals the FIFO. This is the live path — the producer is some
    other process that called `tmuxllm send`."""
    runner, calls = _record_runner()

    # Run supervisor in a background thread with a small iteration cap.
    finished = threading.Event()
    result = {"processed": 0}

    def _run():
        result["processed"] = ps.supervise(
            agent_alpha,
            runner=runner,
            max_iterations=1,
            setup_signals=False,
        )
        finished.set()

    t = threading.Thread(target=_run, daemon=True)
    t.start()

    # Give the supervisor a moment to open the FIFO and block on read.
    time.sleep(0.1)

    # Now write a task and signal the FIFO — supervisor wakes up,
    # processes the task, then exits because max_iterations=1.
    task = p.TaskEnvelope(id="t-live", goal="live task", created_at=time.time())
    p.write_task(agent_alpha, task)
    p.signal_inbox(agent_alpha)

    finished.wait(timeout=5.0)
    t.join(timeout=1.0)
    assert not t.is_alive(), "supervisor thread didn't exit cleanly"
    assert result["processed"] == 1
    assert calls[0].id == "t-live"


def test_supervise_writes_result_envelope_with_meta_passed_through(agent_alpha):
    runner, _ = _record_runner()
    task = p.TaskEnvelope(
        id="t-meta",
        goal="g",
        created_at=1.0,
        meta={"correlation_id": "abc-123"},
    )
    p.write_task(agent_alpha, task)
    ps.supervise(agent_alpha, runner=runner, max_iterations=0, setup_signals=False)

    out = p.ResultEnvelope.from_json((p.outbox_dir(agent_alpha) / "t-meta.json").read_text())
    assert out.meta == {"correlation_id": "abc-123"}, "meta must round-trip task → result"
    assert out.status == "success"


def test_supervise_handles_runner_exception_as_error_envelope(agent_alpha):
    """A runner that raises should not crash the supervisor — that task
    becomes an error envelope, the loop continues."""

    def boom(_name, _task):
        raise RuntimeError("kaboom")

    p.write_task(agent_alpha, p.TaskEnvelope(id="t-boom", goal="g", created_at=0.0))
    ps.supervise(agent_alpha, runner=boom, max_iterations=0, setup_signals=False)

    out = p.ResultEnvelope.from_json((p.outbox_dir(agent_alpha) / "t-boom.json").read_text())
    assert out.status == "error"
    assert "kaboom" in out.summary


def test_supervise_writes_pid_file_and_cleans_up_on_exit(agent_alpha):
    runner, _ = _record_runner()
    pid_seen: list[int] = []

    def runner_capturing_pid(name, task):
        pid_seen.append(int(p.pid_file(name).read_text()))
        return runner(name, task)

    p.write_task(agent_alpha, p.TaskEnvelope(id="t-pid", goal="g", created_at=0.0))
    ps.supervise(agent_alpha, runner=runner_capturing_pid, max_iterations=0, setup_signals=False)

    assert pid_seen == [os.getpid()], "supervisor should have written its pid before runner ran"
    assert not p.pid_file(agent_alpha).is_file(), "pid file must be removed on shutdown"


def test_supervise_skips_malformed_inbox_envelope(agent_alpha):
    """A bad JSON file in the inbox must not crash the supervisor;
    leave it for human inspection and process the rest."""
    bad = p.inbox_dir(agent_alpha) / "bad.json"
    bad.write_text("not json at all {")
    good = p.TaskEnvelope(id="t-good", goal="g", created_at=0.0)
    p.write_task(agent_alpha, good)

    runner, calls = _record_runner()
    ps.supervise(agent_alpha, runner=runner, max_iterations=0, setup_signals=False)

    # Good task was processed; bad one was left in place.
    assert [c.id for c in calls] == ["t-good"]
    assert bad.is_file(), "malformed envelope should remain in inbox for inspection"


def test_supervise_raises_if_agent_dir_missing(runtime_dir):
    """If the agent was never spawned (or was killed and dir removed),
    supervise should fail loudly rather than create a half-state."""

    def runner(_n, _t):
        return {"status": "success"}

    with pytest.raises(FileNotFoundError):
        ps.supervise("nonexistent", runner=runner, max_iterations=0, setup_signals=False)


def test_default_runner_recovers_decisions_from_session_log_on_crash(agent_alpha, monkeypatch):
    """Phase 5 follow-up: when tmuxllm crashes before emitting its own
    JSON envelope (rate-limit, network failure), the supervisor scans
    the per-task session log and surfaces the decisions count via
    `partial_work=True` rather than synthesising decisions=0."""
    p.pane_file(agent_alpha).write_text("%0")
    p.socket_file(agent_alpha).write_text("dummy")

    captured_cmd: list = []

    def fake_run(cmd, **_kwargs):
        captured_cmd.extend(cmd)
        # Find the --session-log path the supervisor passed and seed
        # it with a few decision records before "crashing" tmuxllm.
        i = cmd.index("--session-log")
        log_path = Path(cmd[i + 1])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("w") as f:
            f.write('{"type": "decision", "data": {"tool_call": {"name": "send_line"}}}\n')
            f.write('{"type": "decision", "data": {"tool_call": {"name": "send_line"}}}\n')
            f.write('{"type": "decision", "data": {"tool_call": {"name": "observe"}}}\n')
            # Some non-decision entries to verify we filter
            f.write('{"type": "event", "data": {"kind": "PROMPT_READY"}}\n')

        class R:
            returncode = 1  # tmuxllm crashed
            stdout = ""  # no JSON envelope
            stderr = "Rate limit exceeded\n"

        return R()

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    result = ps._default_runner(
        agent_alpha,
        p.TaskEnvelope(id="t-crash", goal="g", created_at=0.0),
    )
    assert result["status"] == "error"
    assert result["decisions"] == 3, "should count decisions from session log"
    assert result["partial_work"] is True
    assert "Rate limit" in result["summary"]


def test_default_runner_no_partial_work_when_no_decisions_logged(agent_alpha, monkeypatch):
    """A crash that happens before any decision was made (e.g. credit
    error on the very first LLM call) leaves the session log empty.
    `partial_work` must be False — there's nothing to recover."""
    p.pane_file(agent_alpha).write_text("%0")
    p.socket_file(agent_alpha).write_text("dummy")

    def fake_run(cmd, **_kwargs):
        # Don't write to the session log — simulate "crashed before
        # any decision landed".
        class R:
            returncode = 1
            stdout = ""
            stderr = "credit error\n"

        return R()

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    result = ps._default_runner(
        agent_alpha,
        p.TaskEnvelope(id="t-early-fail", goal="g", created_at=0.0),
    )
    assert result["decisions"] == 0
    assert result["partial_work"] is False


def test_default_runner_passes_session_log_flag_to_tmuxllm(agent_alpha, monkeypatch):
    """The supervisor must thread --session-log to tmuxllm so the
    partial-work recovery has data to scan."""
    p.pane_file(agent_alpha).write_text("%0")
    p.socket_file(agent_alpha).write_text("dummy")

    captured_cmds: list = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(cmd)

        class R:
            returncode = 0
            stdout = (
                '{"status":"success","summary":"ok","decisions":1,'
                '"tokens":{"input_tokens":0,"output_tokens":0,'
                '"cache_read_tokens":0,"cache_creation_tokens":0}}'
            )
            stderr = ""

        return R()

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    ps._default_runner(agent_alpha, p.TaskEnvelope(id="t1", goal="g", created_at=0.0))

    cmd = captured_cmds[0]
    assert "--session-log" in cmd
    log_idx = cmd.index("--session-log") + 1
    log_path = Path(cmd[log_idx])
    # Path is per-task, under <agent-dir>/sessions/<task-id>.jsonl
    assert log_path.name == "t1.jsonl"
    assert log_path.parent.name == "sessions"


def test_count_decisions_in_session_log_skips_malformed_lines(tmp_path):
    """Malformed JSON lines (e.g. partial write at crash) must be
    skipped rather than raise — we're already in the error-recovery
    path, can't afford to crash here too."""
    log = tmp_path / "x.jsonl"
    log.write_text(
        '{"type": "decision", "data": {}}\n'
        "not valid json {{{\n"
        '{"type": "decision", "data": {}}\n'
        "\n"  # blank line
        '{"type": "event", "data": {}}\n'
    )
    assert ps._count_decisions_in_session_log(log) == 2


def test_count_decisions_in_session_log_returns_0_for_missing_file(tmp_path):
    assert ps._count_decisions_in_session_log(tmp_path / "missing.jsonl") == 0


def test_default_runner_passes_agent_persona_file_when_present(agent_alpha, monkeypatch):
    """Phase 5: when <agent-dir>/AGENTS.md exists, the default task
    runner adds --agent-persona-file PATH to the tmuxllm invocation
    so the per-task LLM call uses the specialist's persona."""
    persona = p.agent_dir(agent_alpha) / "AGENTS.md"
    persona.write_text("SPECIALIST PERSONA")
    p.pane_file(agent_alpha).write_text("%0")
    p.socket_file(agent_alpha).write_text("dummy-socket")

    captured_cmds: list = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(cmd)

        class R:
            returncode = 0
            stdout = (
                '{"status":"success","summary":"ok","decisions":1,'
                '"tokens":{"input_tokens":0,"output_tokens":0,'
                '"cache_read_tokens":0,"cache_creation_tokens":0}}'
            )
            stderr = ""

        return R()

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    result = ps._default_runner(
        agent_alpha,
        p.TaskEnvelope(id="t1", goal="g", created_at=0.0),
    )
    assert result["status"] == "success"
    assert captured_cmds, "subprocess.run should have been called"
    cmd = captured_cmds[0]
    assert "--agent-persona-file" in cmd
    assert str(persona) in cmd


def test_default_runner_omits_persona_flag_when_file_absent(agent_alpha, monkeypatch):
    """Without an AGENTS.md in the agent dir, --agent-persona-file must
    NOT be passed — the per-task tmuxllm falls through to the normal
    project / user / bundled precedence."""
    p.pane_file(agent_alpha).write_text("%0")
    p.socket_file(agent_alpha).write_text("dummy-socket")
    # No AGENTS.md created.

    captured_cmds: list = []

    def fake_run(cmd, **_kwargs):
        captured_cmds.append(cmd)

        class R:
            returncode = 0
            stdout = (
                '{"status":"success","summary":"ok","decisions":1,'
                '"tokens":{"input_tokens":0,"output_tokens":0,'
                '"cache_read_tokens":0,"cache_creation_tokens":0}}'
            )
            stderr = ""

        return R()

    monkeypatch.setattr(ps.subprocess, "run", fake_run)
    ps._default_runner(
        agent_alpha,
        p.TaskEnvelope(id="t2", goal="g", created_at=0.0),
    )
    assert captured_cmds
    assert "--agent-persona-file" not in captured_cmds[0]
