"""Tests for tmuxllm.persistent_cli — spawn / list / send / wait / kill.

Most tests fake tmux + the supervisor subprocess so they're fast and
don't depend on tmux being present. The end-to-end test
(`test_persistent_e2e_full_lifecycle`) is real: it spawns a real
supervisor + real tmux pane and exercises spawn → send → wait → kill.
That one is gated on tmux being on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from tmuxllm import persistent as p
from tmuxllm import persistent_cli as pc


@pytest.fixture
def runtime_dir(tmp_path, monkeypatch):
    rd = tmp_path / "runtime"
    rd.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rd))
    return rd


# ---- send / wait / list / kill (no tmux required) ----


def test_send_rejects_invalid_name(runtime_dir, capsys):
    rc = pc.cmd_send("../escape", "g")
    assert rc == 2
    assert "invalid agent name" in capsys.readouterr().err


def test_send_fails_when_agent_not_running(runtime_dir, capsys):
    rc = pc.cmd_send("nonexistent", "g")
    assert rc == 1
    assert "not running" in capsys.readouterr().err


def test_send_writes_envelope_and_signals_fifo(runtime_dir, capsys):
    """A live agent (we fake aliveness with our own pid) accepts a
    task. The envelope must land in inbox and the FIFO must be readable."""
    name = "alpha"
    p.agent_dir(name).mkdir(parents=True)
    p.inbox_dir(name).mkdir()
    os.mkfifo(str(p.inbox_fifo(name)))
    p.pid_file(name).write_text(str(os.getpid()))

    # Open FIFO for reading in non-blocking mode so signal_inbox
    # doesn't block the test (no other reader).
    fd = os.open(str(p.inbox_fifo(name)), os.O_RDONLY | os.O_NONBLOCK)
    try:
        rc = pc.cmd_send(name, "do something")
        assert rc == 0
        # Stdout has the new task id.
        out = capsys.readouterr().out.strip()
        assert out, "task id should be printed"
        # Inbox has exactly one envelope with our goal.
        envelopes = list(p.inbox_dir(name).iterdir())
        assert len(envelopes) == 1
        env = p.TaskEnvelope.from_json(envelopes[0].read_text())
        assert env.goal == "do something"
        assert env.id == out
        # FIFO got the wake-up byte.
        for _ in range(10):
            try:
                assert os.read(fd, 1) == b"1"
                return
            except BlockingIOError:
                time.sleep(0.01)
        pytest.fail("FIFO had no data after cmd_send")
    finally:
        os.close(fd)


def test_send_with_wait_blocks_and_returns_envelope_status(runtime_dir, capsys):
    """Phase 5 piece 5: --wait blocks until outbox lands, prints the
    envelope, exits with the task's success/failure flavor (success → 0,
    anything else → 1)."""
    import threading

    name = "alpha"
    p.agent_dir(name).mkdir(parents=True)
    p.inbox_dir(name).mkdir()
    os.mkfifo(str(p.inbox_fifo(name)))
    p.pid_file(name).write_text(str(os.getpid()))
    p.outbox_dir(name).mkdir(parents=True)

    fd = os.open(str(p.inbox_fifo(name)), os.O_RDONLY | os.O_NONBLOCK)
    try:

        def fake_supervisor():
            for _ in range(50):
                items = list(p.inbox_dir(name).iterdir())
                if items:
                    task = p.TaskEnvelope.from_json(items[0].read_text())
                    p.write_result(
                        name,
                        p.ResultEnvelope(
                            id=task.id,
                            status="success",
                            summary="ok from fake",
                            decisions=1,
                            tokens={
                                "input_tokens": 1,
                                "output_tokens": 1,
                                "cache_read_tokens": 0,
                                "cache_creation_tokens": 0,
                            },
                            started_at=0.0,
                            completed_at=0.5,
                        ),
                    )
                    return
                time.sleep(0.05)

        threading.Thread(target=fake_supervisor, daemon=True).start()

        rc = pc.cmd_send(name, "do something", wait=True, wait_timeout_s=5.0)
        assert rc == 0, "success status should give exit 0"
        out = capsys.readouterr().out
        assert '"status": "success"' in out
        assert "ok from fake" in out
    finally:
        os.close(fd)


def test_send_with_wait_returns_1_on_failure_status(runtime_dir, capsys):
    """status=failure → exit 1. The cli.main root-routing branch relies
    on this to propagate failures from a long-running root agent."""
    import threading

    name = "alpha"
    p.agent_dir(name).mkdir(parents=True)
    p.inbox_dir(name).mkdir()
    os.mkfifo(str(p.inbox_fifo(name)))
    p.pid_file(name).write_text(str(os.getpid()))
    p.outbox_dir(name).mkdir(parents=True)

    fd = os.open(str(p.inbox_fifo(name)), os.O_RDONLY | os.O_NONBLOCK)
    try:

        def fake_supervisor():
            for _ in range(50):
                items = list(p.inbox_dir(name).iterdir())
                if items:
                    task = p.TaskEnvelope.from_json(items[0].read_text())
                    p.write_result(
                        name,
                        p.ResultEnvelope(
                            id=task.id,
                            status="failure",
                            summary="task said no",
                            decisions=2,
                            tokens={
                                "input_tokens": 0,
                                "output_tokens": 0,
                                "cache_read_tokens": 0,
                                "cache_creation_tokens": 0,
                            },
                            started_at=0.0,
                            completed_at=0.5,
                        ),
                    )
                    return
                time.sleep(0.05)

        threading.Thread(target=fake_supervisor, daemon=True).start()

        rc = pc.cmd_send(name, "do something", wait=True, wait_timeout_s=5.0)
        assert rc == 1
    finally:
        os.close(fd)


def test_send_help_documents_wait_flag(capsys):
    with pytest.raises(SystemExit) as ei:
        pc.main(["send", "--help"])
    assert ei.value.code == 0
    assert "--wait" in capsys.readouterr().out


def test_wait_returns_envelope_when_outbox_arrives(runtime_dir):
    name = "alpha"
    p.outbox_dir(name).mkdir(parents=True)
    result = p.ResultEnvelope(
        id="t-1",
        status="success",
        summary="ok",
        decisions=2,
        tokens={
            "input_tokens": 5,
            "output_tokens": 1,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
        },
        started_at=1.0,
        completed_at=2.0,
    )
    p.write_result(name, result)

    rc = pc.cmd_wait(name, "t-1", timeout=1.0)
    assert rc == 0


def test_wait_times_out_when_no_result(runtime_dir, capsys):
    p.outbox_dir("alpha").mkdir(parents=True)
    rc = pc.cmd_wait("alpha", "t-missing", timeout=0.2)
    assert rc == 1
    assert "timeout" in capsys.readouterr().err


def test_list_empty(runtime_dir, capsys):
    rc = pc.cmd_list()
    assert rc == 0
    err = capsys.readouterr().err
    assert "no agents" in err


def test_list_one_dead_one_alive(runtime_dir, capsys):
    p.agent_dir("dead").mkdir(parents=True)
    p.pid_file("dead").write_text("99999999")  # PID that won't exist
    p.agent_dir("live").mkdir(parents=True)
    p.pid_file("live").write_text(str(os.getpid()))

    rc = pc.cmd_list()
    assert rc == 0
    lines = capsys.readouterr().out.splitlines()
    # Skip the header; the two agent rows must appear in alphabetical
    # order. Match by line-startswith to avoid false matches against
    # the "alive" column header.
    rows = [ln for ln in lines if ln.startswith("dead") or ln.startswith("live")]
    assert [r.split()[0] for r in rows] == ["dead", "live"]
    # Aliveness column reflects reality.
    dead_row = next(r for r in rows if r.startswith("dead"))
    live_row = next(r for r in rows if r.startswith("live"))
    assert "no" in dead_row.split()
    assert "yes" in live_row.split()


def test_kill_removes_dir_for_dead_agent(runtime_dir, capsys):
    """Killing an agent whose pid is stale should still clean up the
    runtime dir — that's how users garbage-collect crashed agents."""
    p.agent_dir("zombie").mkdir(parents=True)
    p.pid_file("zombie").write_text("99999999")
    rc = pc.cmd_kill("zombie")
    assert rc == 0
    assert not p.agent_dir("zombie").exists()


def test_kill_invalid_name_returns_2(capsys):
    rc = pc.cmd_kill("../escape")
    assert rc == 2


def test_kill_no_such_agent(runtime_dir, capsys):
    rc = pc.cmd_kill("ghost")
    assert rc == 1
    assert "no such agent" in capsys.readouterr().err


# ---- spawn (no tmux: monkeypatched _spawn_tmux_session) ----


def test_spawn_rejects_invalid_name(runtime_dir, capsys):
    rc = pc.cmd_spawn("not valid", profile=None)
    assert rc == 2


def test_spawn_refuses_when_already_running(runtime_dir, capsys):
    p.agent_dir("dup").mkdir(parents=True)
    p.pid_file("dup").write_text(str(os.getpid()))
    rc = pc.cmd_spawn("dup", profile=None)
    assert rc == 1
    assert "already running" in capsys.readouterr().err


def test_spawn_with_persona_file_installs_agents_md(runtime_dir, tmp_path, monkeypatch):
    """Phase 5: --persona-file PATH copies the file to <agent-dir>/AGENTS.md
    BEFORE the supervisor starts, so the very first task picks up the
    role-shaped persona."""
    monkeypatch.setattr(pc, "_spawn_tmux_session", lambda _cwd: ("test-sock", "%99"))

    class StubProc:
        def __init__(self, name):
            self.pid = os.getpid()
            self.returncode = None
            p.pid_file(name).write_text(str(os.getpid()))

        def poll(self):
            return None

    monkeypatch.setattr(pc, "_launch_supervisor", lambda n, _log: StubProc(n))

    persona_src = tmp_path / "calendar-persona.md"
    persona_src.write_text("CALENDAR PERSONA — gcalcli first")

    rc = pc.cmd_spawn("calendar", profile=None, persona_file=str(persona_src))
    assert rc == 0
    installed = p.agent_dir("calendar") / "AGENTS.md"
    assert installed.read_text() == "CALENDAR PERSONA — gcalcli first"


def test_spawn_with_persona_file_missing_fails_before_tmux(runtime_dir, monkeypatch):
    """Validate persona_file up-front so a typo doesn't leave a half-
    spawned agent on the filesystem with a missing pane."""
    spawn_called = [False]

    def fake_spawn(_cwd):
        spawn_called[0] = True
        return ("test-sock", "%99")

    monkeypatch.setattr(pc, "_spawn_tmux_session", fake_spawn)

    rc = pc.cmd_spawn("alpha", profile=None, persona_file="/nope/missing.md")
    assert rc == 2
    assert spawn_called[0] is False, "tmux must not be spawned when persona is invalid"
    assert not p.agent_dir("alpha").exists()


def test_spawn_with_bootstrap_drops_task_in_inbox(runtime_dir, monkeypatch):
    """--bootstrap GOAL queues a first task in the inbox at spawn time
    so the supervisor's drain-pending pass picks it up before its
    first FIFO read."""
    monkeypatch.setattr(pc, "_spawn_tmux_session", lambda _cwd: ("test-sock", "%99"))

    class StubProc:
        def __init__(self, name):
            self.pid = os.getpid()
            self.returncode = None
            p.pid_file(name).write_text(str(os.getpid()))

        def poll(self):
            return None

    monkeypatch.setattr(pc, "_launch_supervisor", lambda n, _log: StubProc(n))

    rc = pc.cmd_spawn("monitor", profile=None, bootstrap="watch /var/log/syslog")
    assert rc == 0

    inbox = list(p.inbox_dir("monitor").iterdir())
    assert len(inbox) == 1
    env = p.TaskEnvelope.from_json(inbox[0].read_text())
    assert env.goal == "watch /var/log/syslog"


def test_spawn_help_documents_new_flags(capsys):
    """`tmuxllm spawn --help` should mention the Phase 5 flags so users
    discover them without reading source. Argparse exits via SystemExit
    on --help; we capture the printed help text."""
    with pytest.raises(SystemExit) as ei:
        pc.main(["spawn", "--help"])
    # argparse uses code=0 for --help.
    assert ei.value.code == 0
    out = capsys.readouterr().out
    assert "--persona-file" in out
    assert "--bootstrap" in out


def test_spawn_creates_dir_layout_and_starts_supervisor(
    runtime_dir,
    monkeypatch,
    tmp_path,
    capsys,
):
    """Spawn against a fake tmux + a fake supervisor process — verifies
    the whole on-disk layout (FIFO, sockets, profile file, etc.) plus
    the call to spawn the supervisor."""
    monkeypatch.setattr(
        pc,
        "_spawn_tmux_session",
        lambda _cwd: ("test-socket", "%99"),
    )

    # Fake the supervisor launch via the dedicated hook (cleaner than
    # monkeypatching subprocess.Popen, which would also intercept
    # subprocess.run's internal Popen for the tmux spawn).
    started_calls: list = []

    class FakeProc:
        def __init__(self, name):
            self.pid = os.getpid()
            self.returncode = None
            # Write the pid file as the real supervisor would on startup.
            p.pid_file(name).write_text(str(os.getpid()))

        def poll(self):
            return self.returncode

    def fake_launch(name, _log_path):
        started_calls.append(name)
        return FakeProc(name)

    monkeypatch.setattr(pc, "_launch_supervisor", fake_launch)

    rc = pc.cmd_spawn("alpha", profile="openrouter-sonnet")
    assert rc == 0, capsys.readouterr().err

    base = p.agent_dir("alpha")
    assert base.is_dir()
    assert p.inbox_dir("alpha").is_dir()
    assert p.outbox_dir("alpha").is_dir()
    assert p.inbox_fifo("alpha").is_fifo()
    assert p.socket_file("alpha").read_text() == "test-socket"
    assert p.pane_file("alpha").read_text() == "%99"
    assert p.profile_file("alpha").read_text() == "openrouter-sonnet"

    # Supervisor was launched with the right name.
    assert started_calls == ["alpha"]


# ---- main() dispatch + CLI shim integration ----


def test_main_dispatches_each_verb(runtime_dir, capsys):
    # `list` is the only verb safe to call without setup.
    assert pc.main(["list"]) == 0
    # No args at all → usage error.
    assert pc.main([]) == 2
    # Unknown verb.
    assert pc.main(["unknown"]) == 2


def test_cli_shim_routes_persistent_verbs(runtime_dir, monkeypatch, capsys):
    """`tmuxllm list` (without the `skill` prefix) must hit the
    persistent verbs, not be treated as a goal positional."""
    from tmuxllm.cli import main

    rc = main(["list"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "no agents" in err


# ---- end-to-end against real tmux + real supervisor ----


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_spawn_pane_survives_inner_shell_exit(runtime_dir, monkeypatch):
    """The persistent agent's pane must stay alive when its shell exits.

    User flow: spawn → attach → user types `exit` (or shell crashes) →
    pane is supposed to respawn a new shell automatically. Without this
    behaviour, the supervisor outlives its pane and every send/wait
    cycle fails with "no server running" — the bug we hit in real use.
    """
    name = "respawn-test"

    # Stub supervisor via the dedicated launch hook — leaves the real
    # subprocess.run alone for the tmux spawn we want to exercise.
    class StubProc:
        def __init__(self, name):
            self.pid = os.getpid()
            self.returncode = None
            p.pid_file(name).write_text(str(os.getpid()))

        def poll(self):
            return None

    monkeypatch.setattr(pc, "_launch_supervisor", lambda n, _log: StubProc(n))

    try:
        assert pc.cmd_spawn(name, profile=None) == 0
        socket = p.socket_file(name).read_text().strip()
        pane = p.pane_file(name).read_text().strip()

        # Sanity: pane exists.
        list_panes = subprocess.run(
            ["tmux", "-L", socket, "list-panes", "-t", "agent"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert pane in list_panes.stdout

        # Send `exit` twice, simulating a user attaching and ending
        # their shell session twice. Without the respawn loop, the
        # first exit kills the session.
        for _ in range(2):
            subprocess.run(
                ["tmux", "-L", socket, "send-keys", "-t", pane, "exit", "Enter"],
                check=True,
            )
            time.sleep(0.3)

        list_panes2 = subprocess.run(
            ["tmux", "-L", socket, "list-panes", "-t", "agent"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert list_panes2.returncode == 0, "tmux session died — respawn loop is broken"
        assert pane in list_panes2.stdout

        # The respawned shell should accept commands.
        subprocess.run(
            ["tmux", "-L", socket, "send-keys", "-t", pane, "echo SURVIVED_$$", "Enter"],
            check=True,
        )
        time.sleep(0.3)
        capture = subprocess.run(
            ["tmux", "-L", socket, "capture-pane", "-t", pane, "-p"],
            capture_output=True,
            text=True,
            check=True,
        )
        assert "SURVIVED_" in capture.stdout, (
            f"respawned shell didn't accept commands. capture:\n{capture.stdout}"
        )
    finally:
        # Not cmd_kill: the stub wrote pytest's own pid into the pid
        # file, so cmd_kill would SIGTERM the test runner itself.
        socket_path = p.socket_file(name)
        if socket_path.is_file():
            pc._kill_tmux_server(socket_path.read_text().strip())
        shutil.rmtree(p.agent_dir(name), ignore_errors=True)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_persistent_e2e_full_lifecycle(runtime_dir, monkeypatch):
    """Exercise spawn → send → wait → kill against a real supervisor.

    Real supervisor + real tmux pane, but we substitute the task
    runner via a sitecustomize-style trick — the supervisor module
    reads its runner from the module-level _default_runner reference,
    so we monkeypatch that reference in the CHILD process via an
    env-var driven import shim.

    ... too clever. Skip the runner shim and just install a fake
    tmuxllm binary on PATH so the real supervisor's _default_runner
    invokes our fake. Simpler, exercises more code, more realistic."""
    name = "e2e-agent"

    # Put a fake `tmuxllm` binary that returns a canned JSON envelope
    # somewhere on PATH ahead of the real one.
    fake_bin = runtime_dir / "fake-bin"
    fake_bin.mkdir()
    (fake_bin / "tmuxllm").write_text(
        "#!/bin/sh\n"
        'echo \'{"status":"success","summary":"fake","decisions":1,'
        '"tokens":{"input_tokens":1,"output_tokens":1,'
        '"cache_read_tokens":0,"cache_creation_tokens":0}}\'\n',
    )
    (fake_bin / "tmuxllm").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")

    try:
        # Spawn — uses the real _spawn_tmux_session and real Popen.
        rc = pc.cmd_spawn(name, profile=None)
        assert rc == 0, "spawn should succeed against real tmux"
        assert p.is_supervisor_alive(name)

        # Send a task.
        rc = pc.cmd_send(name, "do the e2e thing")
        assert rc == 0

        # Read the inbox to find the assigned task id (cmd_send
        # printed it; capsys is awkward across these subprocess
        # boundaries, so just read it back from disk).
        deadline = time.time() + 5
        outbox_files: list[Path] = []
        while time.time() < deadline:
            outbox_files = list(p.outbox_dir(name).iterdir())
            if outbox_files:
                break
            time.sleep(0.1)
        assert outbox_files, "supervisor should have produced an outbox file"
        result = p.ResultEnvelope.from_json(outbox_files[0].read_text())
        assert result.status == "success"
        assert result.summary == "fake"

        # Inbox should be drained.
        assert list(p.inbox_dir(name).iterdir()) == []

    finally:
        # Always try to kill, even on failure, so we don't leak
        # supervisor processes between test runs.
        pc.cmd_kill(name)

    # After kill, the agent dir is gone and the supervisor is dead.
    assert not p.agent_dir(name).exists()


# ---- teardown-leak regressions: spawn failure paths must not leak ----


def _new_agent_sockets(before: set[str]) -> set[str]:
    """tmuxllm-agent-* entries in tmux's socket dir that appeared since
    `before`. tmux on macOS doesn't always unlink sockets on kill-server,
    so a clean teardown must leave no NEW entries — live or dead."""
    sock_dir = Path(f"/tmp/tmux-{os.getuid()}")  # noqa: S108 — tmux's dir, not ours
    now = {e.name for e in sock_dir.iterdir()} if sock_dir.is_dir() else set()
    return {n for n in now - before if n.startswith("tmuxllm-agent-")}


def _snapshot_sockets() -> set[str]:
    sock_dir = Path(f"/tmp/tmux-{os.getuid()}")  # noqa: S108
    return {e.name for e in sock_dir.iterdir()} if sock_dir.is_dir() else set()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_spawn_kills_tmux_server_when_supervisor_dies(runtime_dir, monkeypatch):
    """Supervisor exits prematurely → cmd_spawn must kill the tmux
    server it just created (previously it leaked a live server whose
    socket record the same branch rmtree'd — unadoptable forever) and
    must leave the agent dir so the supervisor.log its error message
    references actually exists."""
    before = _snapshot_sockets()
    monkeypatch.setattr(
        pc, "_launch_supervisor", lambda name, log_path: subprocess.Popen(["false"])
    )
    rc = pc.cmd_spawn("dies-early", profile=None)
    assert rc == 1
    leaked = _new_agent_sockets(before)
    assert leaked == set(), f"leaked tmux sockets/servers: {sorted(leaked)}"
    assert p.agent_dir("dies-early").is_dir(), (
        "agent dir must survive so the referenced supervisor.log is readable"
    )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_spawn_registration_timeout_kills_server_and_supervisor(runtime_dir, monkeypatch):
    """Supervisor stays alive but never registers → cmd_spawn must kill
    both the tmux server and the abandoned supervisor process."""
    before = _snapshot_sockets()
    monkeypatch.setattr(pc, "_REGISTER_DEADLINE_S", 0.5, raising=False)
    procs: list[subprocess.Popen] = []

    def fake_launch(name, log_path):
        proc = subprocess.Popen(["sleep", "60"])
        procs.append(proc)
        return proc

    monkeypatch.setattr(pc, "_launch_supervisor", fake_launch)
    rc = pc.cmd_spawn("never-registers", profile=None)
    assert rc == 1
    leaked = _new_agent_sockets(before)
    assert leaked == set(), f"leaked tmux sockets/servers: {sorted(leaked)}"
    assert procs, "fake supervisor was not launched"
    try:
        procs[0].wait(timeout=3)
    except subprocess.TimeoutExpired:
        procs[0].kill()
        pytest.fail("abandoned supervisor process was left running")


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not on PATH")
def test_kill_unlinks_tmux_socket_file(runtime_dir):
    """cmd_kill must remove the socket file after kill-server — tmux on
    macOS doesn't always unlink it, and dead socket files accumulate."""
    before = _snapshot_sockets()
    sock, _pane = pc._spawn_tmux_session(str(Path.cwd()))
    base = p.agent_dir("sockful")
    base.mkdir(parents=True)
    p.socket_file("sockful").write_text(sock)
    rc = pc.cmd_kill("sockful")
    assert rc == 0
    leaked = _new_agent_sockets(before)
    assert leaked == set(), f"socket file left behind after kill: {sorted(leaked)}"
