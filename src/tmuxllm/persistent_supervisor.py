"""Per-agent supervisor: blocks on inbox FIFO, processes tasks serially.

One supervisor per persistent agent. Owns the agent's tmux pane (so
shell state — env, cwd, history — persists across tasks) but not the
LLM conversation: each task is a fresh `tmuxllm --pane <pane> --json
--no-dispatch <goal>` call. The LLM done()s after each task; the
supervisor stays alive to receive the next.

This separation matters: persistence lives in the *pane* (the shell
process the agent drives), not in a forever-running LLM conversation
that would have to handle done() the wrong way.

Entry point: `python -m tmuxllm.persistent_supervisor <name>`. The
spawn CLI verb invokes this in a daemonized child.
"""

# ruff: noqa: T201, S603, S607
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from . import persistent as p

# Type alias for clarity in tests. A runner takes (agent_name, task)
# and returns a result-shaped dict (status, summary, decisions, tokens).
TaskRunner = Callable[[str, p.TaskEnvelope], dict]


def _default_runner(name: str, task: p.TaskEnvelope) -> dict:
    """Shell out to `tmuxllm --pane <pane> --json --no-dispatch <goal>`.

    Reads the agent's stored pane, socket, and profile. Returns the
    structured envelope tmuxllm emits on stdout, or a synthetic error
    envelope if the call failed before producing JSON.
    """
    try:
        pane = p.pane_file(name).read_text().strip()
        socket = p.socket_file(name).read_text().strip()
    except OSError as e:
        return {
            "status": "error",
            "summary": f"agent state missing: {e}",
            "decisions": 0,
            "tokens": _empty_tokens(),
        }

    # Per-task session log (Phase 5 follow-up). When tmuxllm crashes
    # before emitting its own JSON envelope (rate-limit, network
    # failure, kill -9), the session log up to the crash point is
    # the only record of what work happened. Pin it to a known path
    # under the agent dir so we can read it back on error and surface
    # the dispatched-decisions count via partial_work, instead of
    # synthesising decisions=0 and losing the work-in-progress record.
    sessions_dir = p.agent_dir(name) / "sessions"
    sessions_dir.mkdir(exist_ok=True)
    session_log = sessions_dir / f"{task.id}.jsonl"

    cmd = [
        "tmuxllm",
        "--pane",
        pane,
        "--tmux-socket",
        socket,
        "--json",
        "--no-dispatch",
        "--session-log",
        str(session_log),
    ]
    profile_path = p.profile_file(name)
    if profile_path.is_file():
        profile = profile_path.read_text().strip()
        if profile:
            cmd.extend(["--profile", profile])
    # Phase 5: thread per-agent persona into the per-task tmuxllm call.
    # If the agent dir contains an AGENTS.md, pass it as the agent's
    # system-prompt persona override. Lets a spawn-archetype skill
    # write a role-shaped persona to disk at spawn time and have it
    # apply on every task without restart.
    persona_path = p.agent_dir(name) / "AGENTS.md"
    if persona_path.is_file():
        cmd.extend(["--agent-persona-file", str(persona_path)])
    cmd.append(task.goal)

    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    # tmuxllm --json emits one JSON object on stdout; stderr carries
    # routing/log lines. Parse the last JSON-shaped line for resilience.
    for line in reversed(proc.stdout.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            continue
        # Backfill any keys the result envelope expects but the agent
        # didn't emit (older tmuxllm versions etc.).
        parsed.setdefault("status", "error")
        parsed.setdefault("summary", "")
        parsed.setdefault("decisions", 0)
        parsed.setdefault("tokens", _empty_tokens())
        return parsed

    # No JSON envelope on stdout — tmuxllm crashed mid-stream. Recover
    # what we can from the session log so the user sees that work
    # actually happened (and how much) rather than a misleading
    # "decisions=0" envelope.
    decisions_observed = _count_decisions_in_session_log(session_log)
    return {
        "status": "error",
        "summary": (
            f"tmuxllm exited {proc.returncode} with no JSON envelope; "
            f"stderr tail: {proc.stderr[-200:].strip()}"
        ),
        "decisions": decisions_observed,
        "tokens": _empty_tokens(),
        "partial_work": decisions_observed > 0,
    }


def _count_decisions_in_session_log(path: Path) -> int:
    """Count `type: decision` records in a JSONL session log.

    JSONL is line-oriented; even if the file is truncated mid-write
    (process killed -9), all lines up to the kill are complete. Bad
    lines are silently skipped — better to under-report than crash
    while synthesising the error envelope.
    """
    if not path.is_file():
        return 0
    n = 0
    try:
        with path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "decision":
                    n += 1
    except OSError:
        return 0
    return n


def _empty_tokens() -> dict:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
    }


def _process_pending(name: str, runner: TaskRunner) -> int:
    """Process every task currently in `inbox/<name>/`.

    Returns the number of tasks processed. Files are read in
    name-sorted order — the timestamp prefix in `make_task_id()`
    means oldest-first.
    """
    inbox = p.inbox_dir(name)
    if not inbox.is_dir():
        return 0
    pending = sorted(f for f in inbox.iterdir() if f.is_file() and f.suffix == ".json")
    for task_path in pending:
        try:
            task = p.TaskEnvelope.from_json(task_path.read_text())
        except (json.JSONDecodeError, OSError):
            # Malformed envelope: leave it in inbox for human inspection
            # rather than silently deleting. Skip and continue.
            print(
                f"[supervisor:{name}] malformed task envelope: {task_path}",
                file=sys.stderr,
            )
            continue
        started = time.time()
        try:
            result_data = runner(name, task)
        except Exception as e:  # noqa: BLE001 - runner may be arbitrary code
            result_data = {
                "status": "error",
                "summary": f"runner raised: {type(e).__name__}: {e}",
                "decisions": 0,
                "tokens": _empty_tokens(),
            }
        completed = time.time()
        result = p.ResultEnvelope(
            id=task.id,
            status=result_data.get("status", "error"),
            summary=result_data.get("summary", ""),
            decisions=result_data.get("decisions", 0),
            tokens=result_data.get("tokens", _empty_tokens()),
            started_at=started,
            completed_at=completed,
            meta=task.meta,
            partial_work=result_data.get("partial_work", False),
        )
        p.write_result(name, result)
        # Remove the task envelope only after the result is durable.
        task_path.unlink(missing_ok=True)
    return len(pending)


# Shutdown coordination: SIGTERM/SIGINT set a flag; the loop checks it
# between iterations. This lets `tmuxllm kill` terminate cleanly even
# if the supervisor is blocked in a long-running task runner — the
# in-flight task completes, then the loop notices and exits.
_shutdown_requested = False


def _request_shutdown(_signum: int, _frame) -> None:
    global _shutdown_requested
    _shutdown_requested = True


def supervise(
    name: str,
    *,
    runner: TaskRunner | None = None,
    max_iterations: int | None = None,
    setup_signals: bool = True,
) -> int:
    """Run the supervisor loop until shutdown.

    `max_iterations` caps the number of FIFO read iterations — useful
    in tests so a stuck supervisor doesn't hang. `setup_signals`
    controls whether SIGTERM/SIGINT install the shutdown handler;
    tests pass False to keep pytest's signal handling intact.

    Returns the number of tasks processed across the whole lifetime.
    """
    global _shutdown_requested
    _shutdown_requested = False

    runner = runner or _default_runner
    base = p.agent_dir(name)
    if not base.is_dir():
        raise FileNotFoundError(f"agent dir missing: {base}")

    # Write our pid so `is_supervisor_alive` can find us.
    p.pid_file(name).write_text(str(os.getpid()))

    if setup_signals:
        signal.signal(signal.SIGTERM, _request_shutdown)
        signal.signal(signal.SIGINT, _request_shutdown)

    fifo = p.inbox_fifo(name)
    # Open the FIFO O_RDWR so we never see EOF — the process is its
    # own keep-alive writer. Standard idiom for long-lived FIFO servers.
    # Without this, when all external writers disconnect, the next read()
    # returns 0 bytes and the loop spins.
    fd = os.open(str(fifo), os.O_RDWR)

    processed = 0
    try:
        # Drain any tasks that landed before the supervisor came up.
        processed += _process_pending(name, runner)

        iteration = 0
        while not _shutdown_requested:
            if max_iterations is not None and iteration >= max_iterations:
                break
            iteration += 1
            # Block until at least one byte arrives. We don't care
            # about content — the byte is just a wake-up signal.
            try:
                os.read(fd, 64)
            except InterruptedError:
                continue  # signal arrived; loop check picks it up
            if _shutdown_requested:
                break
            processed += _process_pending(name, runner)
    finally:
        os.close(fd)
        # Best-effort pid file cleanup so `is_supervisor_alive`
        # immediately reports False after shutdown.
        try:
            p.pid_file(name).unlink()
        except FileNotFoundError:
            pass
    return processed


def main(argv: list[str] | None = None) -> int:
    """Entry point for `python -m tmuxllm.persistent_supervisor <name>`."""
    if argv is None:
        argv = sys.argv[1:]
    if len(argv) != 1:
        print("usage: tmuxllm.persistent_supervisor <name>", file=sys.stderr)
        return 2
    try:
        supervise(argv[0])
    except FileNotFoundError as e:
        print(f"supervisor: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
