"""Persistent multi-agent IPC — Phase 4 of the skills architecture.

Convention:
    $XDG_RUNTIME_DIR/tmuxllm/agents/<name>/
        inbox/<id>.json     task envelopes (producer writes)
        outbox/<id>.json    result envelopes (supervisor writes)
        inbox.fifo          wake-up signal (producer writes 1 byte)
        pid                 supervisor PID
        socket              tmux socket name
        pane                tmux pane id
        profile             TMUXLLM_PROFILE used per task

Process model: one supervisor per agent. The supervisor owns the tmux
pane and the inbox FIFO. Each task envelope spawns one tmuxllm
invocation against that pane (`tmuxllm --pane <pane> --json
--no-dispatch <goal>`); the supervisor writes the resulting JSON to the
outbox. The LLM agent done()s after each task — persistence lives in
the supervisor + tmux pane, not in a long-running LLM conversation.

This module is data-and-conventions only. The supervisor loop lives in
`tmuxllm.persistent_supervisor` and the CLI verbs in `tmuxllm.cli`.
"""

# ruff: noqa: S108  # /tmp paths are part of the XDG_RUNTIME_DIR fallback contract
from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

# Agent name validation: alphanumerics, hyphens, underscores. No slashes
# (those imply namespacing — different concept), no spaces, no
# pathy characters. Bounded length so the runtime dir doesn't grow path
# components past filesystem limits.
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,62}$")


def is_valid_agent_name(name: str) -> bool:
    """Validate an agent name. Used by spawn/send/etc to fail fast on
    malformed input rather than letting a bad name corrupt the runtime
    directory layout."""
    return bool(_NAME_RE.match(name))


def agents_root() -> Path:
    """Root directory for all persistent agents.

    Honours $XDG_RUNTIME_DIR (Linux convention for ephemeral per-user
    runtime state) when set; otherwise falls back to /tmp/tmuxllm-<uid>.
    macOS does not set XDG_RUNTIME_DIR by default, so the fallback is
    the practical default there.
    """
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "tmuxllm" / "agents"
    return Path(f"/tmp/tmuxllm-{os.getuid()}/agents")


def agent_dir(name: str) -> Path:
    return agents_root() / name


def inbox_dir(name: str) -> Path:
    return agent_dir(name) / "inbox"


def outbox_dir(name: str) -> Path:
    return agent_dir(name) / "outbox"


def inbox_fifo(name: str) -> Path:
    return agent_dir(name) / "inbox.fifo"


def pid_file(name: str) -> Path:
    return agent_dir(name) / "pid"


def pane_file(name: str) -> Path:
    return agent_dir(name) / "pane"


def socket_file(name: str) -> Path:
    return agent_dir(name) / "socket"


def profile_file(name: str) -> Path:
    return agent_dir(name) / "profile"


def make_task_id() -> str:
    """Generate a sortable, unique task id.

    Format: `YYYYMMDDTHHMMSS-<6 hex>`. Time prefix orders the inbox
    naturally; the suffix breaks ties when two tasks land in the same
    second.
    """
    ts = time.strftime("%Y%m%dT%H%M%S", time.localtime())
    return f"{ts}-{uuid.uuid4().hex[:6]}"


@dataclass(frozen=True)
class TaskEnvelope:
    """Inbox task — what `tmuxllm send` writes."""

    id: str
    goal: str
    created_at: float
    # Optional caller-supplied metadata. Free-form; the supervisor
    # passes it through to the result envelope so callers can correlate.
    meta: dict = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "goal": self.goal,
                "created_at": self.created_at,
                "meta": self.meta,
            },
        )

    @classmethod
    def from_json(cls, text: str) -> TaskEnvelope:
        d = json.loads(text)
        return cls(
            id=d["id"],
            goal=d["goal"],
            created_at=d["created_at"],
            meta=d.get("meta", {}),
        )


@dataclass(frozen=True)
class ResultEnvelope:
    """Outbox result — what the supervisor writes after running a task.

    `partial_work` (Phase 5 follow-up): True when the per-task tmuxllm
    process crashed before emitting its own JSON envelope BUT had
    already produced one or more dispatched decisions visible in the
    session log. The supervisor then synthesises an error envelope with
    `decisions` populated from the session log scan rather than 0, so
    rate-limit / network failures don't wipe the work-in-progress
    record. Defaults False (clean done() emissions never set it).
    """

    id: str
    status: str  # "success" | "failure" | "error"
    summary: str
    decisions: int
    tokens: dict
    started_at: float
    completed_at: float
    meta: dict = field(default_factory=dict)
    partial_work: bool = False

    def to_json(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "status": self.status,
                "summary": self.summary,
                "decisions": self.decisions,
                "tokens": self.tokens,
                "started_at": self.started_at,
                "completed_at": self.completed_at,
                "meta": self.meta,
                "partial_work": self.partial_work,
            },
        )

    @classmethod
    def from_json(cls, text: str) -> ResultEnvelope:
        d = json.loads(text)
        return cls(
            id=d["id"],
            status=d["status"],
            summary=d["summary"],
            decisions=d["decisions"],
            tokens=d["tokens"],
            started_at=d["started_at"],
            completed_at=d["completed_at"],
            meta=d.get("meta", {}),
            partial_work=d.get("partial_work", False),
        )


def write_task(name: str, task: TaskEnvelope) -> Path:
    """Atomically write an inbox task envelope.

    Writes to a temp file in the same dir, then renames — so a watcher
    that scans `inbox/*.json` never sees a half-written file.
    """
    box = inbox_dir(name)
    box.mkdir(parents=True, exist_ok=True)
    final = box / f"{task.id}.json"
    tmp = box / f".{task.id}.json.tmp"
    tmp.write_text(task.to_json())
    tmp.replace(final)
    return final


def write_result(name: str, result: ResultEnvelope) -> Path:
    """Atomically write an outbox result envelope. Same atomic-rename
    pattern as `write_task` so `tmuxllm wait` never reads a partial."""
    box = outbox_dir(name)
    box.mkdir(parents=True, exist_ok=True)
    final = box / f"{result.id}.json"
    tmp = box / f".{result.id}.json.tmp"
    tmp.write_text(result.to_json())
    tmp.replace(final)
    return final


def signal_inbox(name: str) -> None:
    """Wake the supervisor. Writes one byte to the inbox FIFO without
    blocking — if no supervisor is reading, raise FileNotFoundError or
    BrokenPipeError so the caller knows the agent isn't running."""
    fifo = inbox_fifo(name)
    # O_NONBLOCK so a missing reader fails immediately rather than
    # blocking the producer indefinitely. The supervisor opens the FIFO
    # for read at spawn time; if it's not there, the agent is dead.
    fd = os.open(str(fifo), os.O_WRONLY | os.O_NONBLOCK)
    try:
        os.write(fd, b"1")
    finally:
        os.close(fd)


def is_supervisor_alive(name: str) -> bool:
    """Check the agent's pid file and verify the process is alive.

    Returns False if the pid file is missing, malformed, or names a
    non-existent process. Stale pid files happen when the supervisor
    crashes; callers should treat them as "dead agent".
    """
    pf = pid_file(name)
    if not pf.is_file():
        return False
    try:
        pid = int(pf.read_text().strip())
    except (ValueError, OSError):
        return False
    try:
        os.kill(pid, 0)  # signal 0 = "is this pid alive?"
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we can't signal it (uid mismatch). For our
        # use case (per-user agents in $XDG_RUNTIME_DIR/<uid>/) this
        # shouldn't happen, but treat as alive defensively.
        return True
    return True


@dataclass(frozen=True)
class AgentInfo:
    """Snapshot of one agent's state for `tmuxllm list`."""

    name: str
    pid: int | None
    alive: bool
    inbox_count: int
    outbox_count: int
    profile: str | None
    pane: str | None
    socket: str | None


def list_agents() -> list[AgentInfo]:
    """Enumerate every agent dir under agents_root.

    Returns the snapshot in deterministic name order. Dead agents
    (stale pid file) are still listed so the user can `tmuxllm kill`
    them to clean up.
    """
    root = agents_root()
    if not root.is_dir():
        return []
    out: list[AgentInfo] = []
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        name = child.name
        pid: int | None = None
        try:
            pid = int(pid_file(name).read_text().strip())
        except (FileNotFoundError, ValueError, OSError):
            pid = None
        out.append(
            AgentInfo(
                name=name,
                pid=pid,
                alive=is_supervisor_alive(name),
                inbox_count=_count_jsons(inbox_dir(name)),
                outbox_count=_count_jsons(outbox_dir(name)),
                profile=_safe_read(profile_file(name)),
                pane=_safe_read(pane_file(name)),
                socket=_safe_read(socket_file(name)),
            ),
        )
    return out


def _count_jsons(d: Path) -> int:
    if not d.is_dir():
        return 0
    return sum(1 for f in d.iterdir() if f.is_file() and f.suffix == ".json")


def _safe_read(p: Path) -> str | None:
    try:
        return p.read_text().strip()
    except (FileNotFoundError, OSError):
        return None
