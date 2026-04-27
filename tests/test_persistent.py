"""Tests for tmuxllm.persistent — file conventions and helpers.

The supervisor loop and CLI verbs live in separate modules with their
own tests; these cover the data layer that all three share.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from tmuxllm import persistent as p


@pytest.fixture
def runtime_dir(tmp_path, monkeypatch):
    """Override $XDG_RUNTIME_DIR so each test gets its own agent root."""
    rd = tmp_path / "runtime"
    rd.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rd))
    return rd


def test_agents_root_honours_xdg_runtime_dir(runtime_dir):
    assert p.agents_root() == runtime_dir / "tmuxllm" / "agents"


def test_agents_root_falls_back_when_xdg_unset(monkeypatch):
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert p.agents_root() == Path(f"/tmp/tmuxllm-{os.getuid()}/agents")


def test_path_helpers_are_consistent(runtime_dir):
    """All per-agent paths share a common prefix; this test pins the
    layout so a refactor that splits inbox+outbox across roots trips."""
    base = p.agent_dir("foo")
    assert p.inbox_dir("foo").parent == base
    assert p.outbox_dir("foo").parent == base
    assert p.inbox_fifo("foo").parent == base
    assert p.pid_file("foo").parent == base


def test_is_valid_agent_name_accepts_simple():
    assert p.is_valid_agent_name("calendar")
    assert p.is_valid_agent_name("calendar-agent")
    assert p.is_valid_agent_name("agent_42")
    assert p.is_valid_agent_name("a")


def test_is_valid_agent_name_rejects_pathy_or_empty():
    assert not p.is_valid_agent_name("")
    assert not p.is_valid_agent_name("/etc/passwd")
    assert not p.is_valid_agent_name("../escape")
    assert not p.is_valid_agent_name("with space")
    assert not p.is_valid_agent_name("a/b")  # no slashes — namespacing is a different concept
    # First char must be alphanumeric (not - or _) so completion tools
    # don't treat a name as a flag.
    assert not p.is_valid_agent_name("-flag")
    assert not p.is_valid_agent_name("_priv")


def test_make_task_id_is_unique_and_sortable():
    ids = [p.make_task_id() for _ in range(5)]
    # Uniqueness — the suffix must disambiguate same-second IDs.
    assert len(set(ids)) == 5
    # Sortability: IDs from a later moment sort after earlier ones.
    time.sleep(1.05)
    later = p.make_task_id()
    assert later > max(ids)


def test_task_envelope_round_trips_through_json():
    t = p.TaskEnvelope(
        id="abc-123",
        goal="summarize this week's commits",
        created_at=1700000000.5,
        meta={"priority": "high"},
    )
    parsed = p.TaskEnvelope.from_json(t.to_json())
    assert parsed == t


def test_result_envelope_round_trips_through_json():
    r = p.ResultEnvelope(
        id="abc-123",
        status="success",
        summary="ok",
        decisions=4,
        tokens={
            "input_tokens": 100,
            "output_tokens": 5,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        },
        started_at=1700000000.0,
        completed_at=1700000003.5,
    )
    parsed = p.ResultEnvelope.from_json(r.to_json())
    assert parsed == r


def test_write_task_is_atomic(runtime_dir):
    """write_task must not leave a partial file visible — the rename
    happens only after the temp file is fully written. We verify by
    confirming the canonical path's content matches and no .tmp file
    lingers afterward."""
    task = p.TaskEnvelope(id="t1", goal="do the thing", created_at=time.time())
    path = p.write_task("alpha", task)
    assert path.is_file()
    assert json.loads(path.read_text())["goal"] == "do the thing"
    # No leftover dotfile.
    leftovers = list(p.inbox_dir("alpha").glob(".*tmp"))
    assert leftovers == [], f"unexpected temp files: {leftovers}"


def test_write_result_is_atomic(runtime_dir):
    r = p.ResultEnvelope(
        id="t1",
        status="success",
        summary="done",
        decisions=1,
        tokens={
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        },
        started_at=0.0,
        completed_at=1.0,
    )
    path = p.write_result("alpha", r)
    assert path.is_file()
    assert json.loads(path.read_text())["status"] == "success"


def test_signal_inbox_raises_when_supervisor_absent(runtime_dir):
    """Producer-side: writing to a FIFO with no reader must fail loudly,
    not block. This is what tells `tmuxllm send` that the agent is dead."""
    # No FIFO created — `send` to a never-spawned agent.
    with pytest.raises(FileNotFoundError):
        p.signal_inbox("nope")


def test_signal_inbox_writes_when_reader_present(runtime_dir):
    """Set up a real FIFO + a background reader process, then signal.
    The reader's read() should return the byte we wrote."""
    p.agent_dir("alpha").mkdir(parents=True)
    fifo = p.inbox_fifo("alpha")
    os.mkfifo(str(fifo))

    # Open for read in non-blocking mode so we can verify after the
    # write without hanging the test if signal_inbox does the wrong thing.
    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        p.signal_inbox("alpha")
        # Read should return the byte. Loop briefly in case scheduling
        # delays the write — but the FIFO should have data immediately.
        for _ in range(10):
            try:
                data = os.read(rd, 1)
                assert data == b"1"
                return
            except BlockingIOError:
                time.sleep(0.01)
        pytest.fail("FIFO read returned no data after signal_inbox")
    finally:
        os.close(rd)


def test_is_supervisor_alive_returns_false_when_pid_missing(runtime_dir):
    p.agent_dir("alpha").mkdir(parents=True)
    assert p.is_supervisor_alive("alpha") is False


def test_is_supervisor_alive_returns_false_for_stale_pid(runtime_dir):
    p.agent_dir("alpha").mkdir(parents=True)
    # PID 0 is "the calling process group"; kill(0, 0) is allowed but
    # nonsense semantically. Use a deliberately huge PID we know isn't
    # in use to simulate a crashed supervisor.
    p.pid_file("alpha").write_text("99999999")
    assert p.is_supervisor_alive("alpha") is False


def test_is_supervisor_alive_true_for_self(runtime_dir):
    p.agent_dir("alpha").mkdir(parents=True)
    p.pid_file("alpha").write_text(str(os.getpid()))
    assert p.is_supervisor_alive("alpha") is True


def test_list_agents_empty_when_no_root(runtime_dir):
    assert p.list_agents() == []


def test_list_agents_reports_each_subdir(runtime_dir):
    p.agent_dir("alpha").mkdir(parents=True)
    p.agent_dir("beta").mkdir(parents=True)
    p.pid_file("alpha").write_text(str(os.getpid()))
    p.profile_file("beta").write_text("openrouter-sonnet")
    p.write_task("alpha", p.TaskEnvelope(id="x", goal="g", created_at=0.0))
    agents = p.list_agents()
    by_name = {a.name: a for a in agents}
    assert set(by_name) == {"alpha", "beta"}
    assert by_name["alpha"].alive is True
    assert by_name["alpha"].inbox_count == 1
    assert by_name["alpha"].pid == os.getpid()
    assert by_name["beta"].profile == "openrouter-sonnet"
    assert by_name["beta"].alive is False  # no pid file


def test_list_agents_sorted_by_name(runtime_dir):
    for n in ("zeta", "alpha", "mike"):
        p.agent_dir(n).mkdir(parents=True)
    names = [a.name for a in p.list_agents()]
    assert names == ["alpha", "mike", "zeta"]
