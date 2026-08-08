"""CLI verbs for persistent agents: spawn / list / send / wait / kill.

Wired into `tmuxllm.cli` via a pre-argparse intercept (same pattern
as the `tmuxllm skill` shim). Each verb is a small function returning
an int exit code; tests can call them directly.

The verbs interact with the on-disk conventions defined in
`tmuxllm.persistent` and the supervisor in `tmuxllm.persistent_supervisor`.
"""

# ruff: noqa: T201, S603, S607
from __future__ import annotations

import argparse
import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import persistent as p


def _die(msg: str, code: int = 1) -> int:
    print(f"tmuxllm: {msg}", file=sys.stderr)
    return code


def _launch_supervisor(name: str, log_path: Path) -> subprocess.Popen:
    """Spawn the supervisor as a detached child process.

    Factored out from cmd_spawn so tests can fake the supervisor
    without monkeypatching subprocess.Popen wholesale (which would
    also intercept subprocess.run's internal Popen for the tmux
    spawn).

    `start_new_session=True` gives the supervisor its own session so
    a SIGHUP to the calling shell doesn't kill it. Output goes to a
    per-agent log file for postmortem.
    """
    # Popen dups stdout for the child, so the parent's copy can (and should)
    # be closed once Popen returns — leaking it across the lifetime of the
    # returned proc burns one fd per spawn in any embedder that calls this
    # repeatedly in a single Python process.
    with log_path.open("ab") as log_fp:
        return subprocess.Popen(
            [sys.executable, "-m", "tmuxllm.persistent_supervisor", name],
            stdin=subprocess.DEVNULL,
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )


def _spawn_tmux_session(cwd: str) -> tuple[str, str]:
    """Spawn a persistent tmux session for an agent.

    Returns (socket_name, pane_id).

    The pane runs `while true; do bash -i; done` rather than a single
    interactive shell. Reason: a persistent agent must survive the user
    attaching and typing `exit`. With a plain shell, that exit kills the
    pane → kills the session → kills the tmux server → the supervisor
    is alive but its pane is gone, and every subsequent task fails with
    "no server running". The respawn loop means the user can `exit` the
    inner bash any number of times and the outer loop just spawns a
    fresh interactive bash — pane stays up.

    Differs from cli._spawn_session (used for one-shot agents) where
    the pane's lifecycle matches the agent's lifecycle and there's no
    user-attach-and-exit problem to defend against.
    """
    socket = f"tmuxllm-agent-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "tmux",
            "-L",
            socket,
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "agent",
            "-c",
            cwd,
            "-x",
            "120",
            "-y",
            "30",
            # Outer shell runs the respawn loop; each iteration spawns
            # an interactive bash for the supervisor (and the user, if
            # attached) to drive.
            "bash",
            "-c",
            "while true; do bash -i; done",
        ],
        check=True,
    )
    pane = (
        subprocess.check_output(
            ["tmux", "-L", socket, "display-message", "-p", "-t", "agent", "#{pane_id}"],
        )
        .decode()
        .strip()
    )
    return socket, pane


# How long cmd_spawn waits for the supervisor to register its pid file.
# Module-level so tests can shrink it instead of sitting out the wait.
_REGISTER_DEADLINE_S = 5.0


def _kill_tmux_server(sock_name: str) -> None:
    """Best-effort kill of an agent's tmux server + socket-file unlink.

    tmux on macOS doesn't always unlink the socket file on kill-server
    (same workaround as cli.py / shell_session.py / tests/conftest.py) —
    without the unlink, dead socket files accumulate in /tmp/tmux-<uid>/.
    """
    subprocess.run(
        ["tmux", "-L", sock_name, "kill-server"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    sock_path = Path(f"/tmp/tmux-{os.getuid()}/{sock_name}")  # noqa: S108 — tmux's dir
    with contextlib.suppress(FileNotFoundError):
        sock_path.unlink()


def cmd_spawn(
    name: str,
    profile: str | None,
    *,
    persona_file: str | None = None,
    bootstrap: str | None = None,
) -> int:
    """Start a persistent agent.

    1. Validate name, refuse if an alive agent already owns it.
    2. (Re)create the agent dir + inbox/outbox + FIFO.
    3. Spawn a dedicated tmux session+pane (isolated socket).
    4. Optionally install a persona at `<agent-dir>/AGENTS.md`.
    5. Fork the supervisor as a detached child process.
    6. Wait briefly for the supervisor to register its pid.
    7. Optionally drop a `bootstrap` task envelope in the inbox so the
       agent has its first job lined up before any send call.

    Phase 5: `persona_file` is the file-convention precondition for
    spawn-archetype skills (calendar / email / code-review etc.) to
    write a role-shaped persona at spawn time. `bootstrap` lets a
    spawning skill carry one-shot setup work in the same call as the
    spawn (the agent picks it up immediately on supervisor start).
    """
    if not p.is_valid_agent_name(name):
        return _die(
            f"invalid agent name {name!r} — must match [a-zA-Z0-9][a-zA-Z0-9_-]{{0,62}}",
            code=2,
        )
    if p.is_supervisor_alive(name):
        return _die(f"agent {name!r} is already running")

    # Persona file validation up-front — fail before spawning tmux so
    # we don't leave a half-spawned agent on a typo'd path.
    if persona_file is not None and not Path(persona_file).is_file():
        return _die(f"persona file not found: {persona_file}", code=2)

    base = p.agent_dir(name)
    # Clean stale state from a previous supervisor that crashed.
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)
    p.inbox_dir(name).mkdir()
    p.outbox_dir(name).mkdir()
    os.mkfifo(str(p.inbox_fifo(name)))

    try:
        socket, pane = _spawn_tmux_session(str(Path.cwd()))
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        shutil.rmtree(base, ignore_errors=True)
        return _die(f"failed to spawn tmux session: {e}", code=2)

    p.socket_file(name).write_text(socket)
    p.pane_file(name).write_text(pane)
    if profile:
        p.profile_file(name).write_text(profile)

    # Install the persona BEFORE the supervisor starts so the very
    # first task the agent processes already has the role-shaped
    # system prompt threaded in.
    if persona_file is not None:
        shutil.copyfile(persona_file, base / "AGENTS.md")

    # Spawn the supervisor as a detached child. Factored out so tests
    # can fake just this call without hitting subprocess.Popen
    # internals shared with subprocess.run.
    log_path = base / "supervisor.log"
    proc = _launch_supervisor(name, log_path)

    # Wait for the supervisor to come up. The is_supervisor_alive
    # check looks for pid file + live process — the supervisor writes
    # its pid file early on startup, so this should land within
    # milliseconds. Bail with a clear message if it dies first.
    deadline = time.time() + _REGISTER_DEADLINE_S
    while time.time() < deadline:
        if proc.poll() is not None:
            # Kill the server spawned above — leaking it here left a live
            # `while true; do bash -i; done` pane with no surviving record
            # of its socket name, unreachable even by cmd_kill. Keep the
            # agent dir so the log_path this message points at exists.
            _kill_tmux_server(socket)
            return _die(
                f"supervisor exited prematurely (rc={proc.returncode}); see {log_path} for details",
            )
        if p.is_supervisor_alive(name):
            print(
                f"spawned: name={name} pid={proc.pid} "
                f"pane={pane} socket={socket}" + (f" profile={profile}" if profile else ""),
            )
            print(
                f"  send: tmuxllm send {name} '<goal>'\n  attach: tmux -L {socket} attach -t agent",
                file=sys.stderr,
            )
            # Bootstrap task: drop directly into the inbox + signal the
            # FIFO. The supervisor's drain-pending pass on startup will
            # pick it up before its first FIFO blocking read.
            if bootstrap is not None:
                task = p.TaskEnvelope(
                    id=p.make_task_id(),
                    goal=bootstrap,
                    created_at=time.time(),
                )
                p.write_task(name, task)
                with contextlib.suppress(FileNotFoundError, BrokenPipeError, OSError):
                    p.signal_inbox(name)
                print(f"  bootstrap task: {task.id}", file=sys.stderr)
            return 0
        time.sleep(0.05)
    # Supervisor is alive but never registered — reap it and the server.
    with contextlib.suppress(ProcessLookupError):
        proc.terminate()
    _kill_tmux_server(socket)
    return _die(f"supervisor did not register within {_REGISTER_DEADLINE_S:.0f}s")


def cmd_list() -> int:
    """Print one row per agent under the runtime dir, dead or alive."""
    agents = p.list_agents()
    if not agents:
        print("(no agents)", file=sys.stderr)
        return 0
    name_w = max(len(a.name) for a in agents)
    print(
        f"{'name':<{name_w}}  {'pid':>7}  {'alive':>5}  {'inbox':>5}  {'outbox':>6}  profile",
    )
    for a in agents:
        pid_s = str(a.pid) if a.pid is not None else "-"
        print(
            f"{a.name:<{name_w}}  {pid_s:>7}  "
            f"{'yes' if a.alive else 'no':>5}  "
            f"{a.inbox_count:>5}  {a.outbox_count:>6}  "
            f"{a.profile or '-'}",
        )
    return 0


def cmd_send(
    name: str,
    goal: str,
    *,
    meta: dict | None = None,
    wait: bool = False,
    wait_timeout_s: float = 600.0,
) -> int:
    """Drop a task envelope in `name`'s inbox; signal the FIFO. Prints
    the new task id so the caller can pass it to `tmuxllm wait`.

    When `wait=True`, after queuing the task block until the matching
    outbox envelope arrives (using `cmd_wait` semantics), then print
    the envelope and exit with 0 if status=="success", 1 otherwise.
    The task id is NOT printed in this mode — the result envelope
    carries it. Lets `tmuxllm send <name> "<goal>" --wait` give a
    synchronous experience over the underlying async send/wait
    round-trip; used by the cli.main root-agent auto-routing branch
    so unmatched intents can be routed to a long-running root without
    the user seeing the IPC seam.
    """
    if not p.is_valid_agent_name(name):
        return _die(f"invalid agent name {name!r}", code=2)
    if not p.is_supervisor_alive(name):
        return _die(f"agent {name!r} is not running")
    task = p.TaskEnvelope(
        id=p.make_task_id(),
        goal=goal,
        created_at=time.time(),
        meta=meta or {},
    )
    p.write_task(name, task)
    try:
        p.signal_inbox(name)
    except (FileNotFoundError, BrokenPipeError, OSError) as e:
        return _die(f"failed to signal inbox: {e}")
    if not wait:
        print(task.id)
        return 0
    # Synchronous mode: block on the outbox file, print the result
    # envelope verbatim, exit with success/failure flavor.
    out_path = p.outbox_dir(name) / f"{task.id}.json"
    deadline = time.time() + wait_timeout_s
    while time.time() < deadline:
        if out_path.is_file():
            sys.stdout.write(out_path.read_text())
            sys.stdout.flush()
            try:
                envelope = p.ResultEnvelope.from_json(out_path.read_text())
            except Exception:  # noqa: BLE001 — defensive: malformed envelope
                return 1
            return 0 if envelope.status == "success" else 1
        time.sleep(0.1)
    return _die(f"timeout after {wait_timeout_s:g}s waiting for {name}/{task.id}")


def cmd_wait(name: str, task_id: str, *, timeout: float = 300.0) -> int:
    """Block until `outbox/<task_id>.json` exists; print the envelope.

    Polling-based — portable across Linux/macOS, no inotify dependency.
    Default timeout 5 minutes; callers driving long-running tasks
    should pass a larger value or repeatedly poll."""
    if not p.is_valid_agent_name(name):
        return _die(f"invalid agent name {name!r}", code=2)
    out = p.outbox_dir(name) / f"{task_id}.json"
    deadline = time.time() + timeout
    while time.time() < deadline:
        if out.is_file():
            sys.stdout.write(out.read_text())
            sys.stdout.flush()
            return 0
        time.sleep(0.1)
    return _die(f"timeout after {timeout:g}s waiting for {name}/{task_id}")


def cmd_kill(name: str) -> int:
    """Stop an agent: SIGTERM the supervisor, wake it via FIFO so its
    blocking read returns and it can notice shutdown was requested,
    then clean up the tmux session and agent dir.

    SIGKILL fallback after 5 s in case the supervisor wedged."""
    if not p.is_valid_agent_name(name):
        return _die(f"invalid agent name {name!r}", code=2)
    base = p.agent_dir(name)
    if not base.is_dir():
        return _die(f"no such agent: {name}")

    pid: int | None = None
    if p.is_supervisor_alive(name):
        try:
            pid = int(p.pid_file(name).read_text().strip())
        except (FileNotFoundError, ValueError, OSError):
            pid = None

    if pid is not None:
        # Two-step termination: signal sets the shutdown flag, FIFO
        # write wakes the blocking read so the loop notices it.
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pid = None  # raced with natural shutdown; treat as already dead
        if pid is not None:
            try:
                p.signal_inbox(name)
            except (FileNotFoundError, BrokenPipeError, OSError):
                pass
            deadline = time.time() + 5.0
            while time.time() < deadline:
                if not p.is_supervisor_alive(name):
                    break
                time.sleep(0.1)
            else:
                # Wedged — escalate.
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)

    # Clean up the tmux session if it's still around.
    socket = p.socket_file(name)
    if socket.is_file():
        sock_name = socket.read_text().strip()
        if sock_name:
            _kill_tmux_server(sock_name)

    shutil.rmtree(base, ignore_errors=True)
    print(f"killed: {name}")
    return 0


# ---- argv entry point used by the cli.py shim ----


def main(argv: list[str]) -> int:
    """Dispatch one of {spawn, list, send, wait, kill}.

    `argv` is the post-verb arguments (so for `tmuxllm spawn foo`,
    main is called with ['spawn', 'foo']). The first element is the
    verb; the rest are its args.
    """
    if not argv:
        print(
            "usage: tmuxllm <verb> [args]\n  verbs: spawn list send wait kill",
            file=sys.stderr,
        )
        return 2
    verb, rest = argv[0], argv[1:]

    if verb == "spawn":
        ap = argparse.ArgumentParser(prog="tmuxllm spawn")
        ap.add_argument("name")
        ap.add_argument("--profile", default=None)
        ap.add_argument(
            "--persona-file",
            default=None,
            metavar="PATH",
            help=(
                "Install PATH as <agent-dir>/AGENTS.md so every per-task "
                "tmuxllm invocation threads it as the agent's persona. "
                "Used by spawn-archetype skills to give the agent a role-"
                "shaped system prompt at spawn time."
            ),
        )
        ap.add_argument(
            "--bootstrap",
            default=None,
            metavar="GOAL",
            help=(
                "Drop a task envelope with this goal in the inbox at "
                "spawn time so the agent processes it on supervisor "
                "startup, before any external `tmuxllm send` calls."
            ),
        )
        a = ap.parse_args(rest)
        return cmd_spawn(
            a.name,
            a.profile,
            persona_file=a.persona_file,
            bootstrap=a.bootstrap,
        )

    if verb == "list":
        return cmd_list()

    if verb == "send":
        ap = argparse.ArgumentParser(prog="tmuxllm send")
        ap.add_argument("name")
        ap.add_argument("goal")
        ap.add_argument(
            "--wait",
            action="store_true",
            help=(
                "Block on the result envelope, print it on stdout, exit "
                "0 on status=success / 1 otherwise. Without this flag, "
                "send returns immediately after queueing the task and "
                "prints the task id; the caller polls via `tmuxllm wait`."
            ),
        )
        ap.add_argument(
            "--timeout",
            type=float,
            default=600.0,
            metavar="SECONDS",
            help="With --wait, give up after SECONDS (default 600).",
        )
        a = ap.parse_args(rest)
        return cmd_send(a.name, a.goal, wait=a.wait, wait_timeout_s=a.timeout)

    if verb == "wait":
        ap = argparse.ArgumentParser(prog="tmuxllm wait")
        ap.add_argument("name")
        ap.add_argument("task_id")
        ap.add_argument("--timeout", type=float, default=300.0)
        a = ap.parse_args(rest)
        return cmd_wait(a.name, a.task_id, timeout=a.timeout)

    if verb == "kill":
        ap = argparse.ArgumentParser(prog="tmuxllm kill")
        ap.add_argument("name")
        a = ap.parse_args(rest)
        return cmd_kill(a.name)

    return _die(f"unknown verb: {verb}", code=2)


# Verbs handled by this module — exposed so cli.py knows whether to
# proxy a given argv. Keeping the list here (not in cli.py) means new
# verbs only need to be added in one place.
VERBS = frozenset({"spawn", "list", "send", "wait", "kill"})
