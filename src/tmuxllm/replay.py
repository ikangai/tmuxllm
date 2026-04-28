"""Structured session log for post-hoc analysis and replay.

Addresses design §8 known risk #7: pipe-pane captures what the pane did,
not what the agent *decided*. This module writes a JSONL companion log
capturing the three causal streams the pane log doesn't see:

  - events   — what the Sensor + Classifier saw (via AgentState.on_push)
  - decisions — what the Reasoner chose (tool_call + reasoning_epoch)
  - dispatch — what actually executed against the pane (and the result)

Each line is a self-contained record with a wall-clock timestamp, a type
tag, and a `data` object. The log is private (0o600) because events and
tool_call args can contain pane output (and therefore any secrets the
pane echoed). Writes are line-flushed so a crash doesn't lose the trail.

Not a replay harness — reconstituting the agent loop from this log is
Phase-3+ work. What you get now is a structured audit/debug trail.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from io import TextIOWrapper

    from .bucket import BucketRelease
    from .events import Event
    from .llm import LLMCallRecord
    from .reasoner import Decision


def _event_to_dict(ev: Event) -> dict[str, Any]:
    """Serialise an Event with enum values as strings (JSON-safe)."""
    return {
        "ts": ev.ts,
        "tier": ev.tier.value,
        "kind": ev.kind.value,
        "payload": dict(ev.payload),
    }


def _decision_to_dict(d: Decision) -> dict[str, Any]:
    tc = d.tool_call
    out: dict[str, Any] = {
        "tool_call": {"name": tc.name, "args": dict(tc.args)},
        "reasoning_epoch": d.reasoning_epoch,
    }
    # Only attach usage when the provider reported it. Omitting the key
    # preserves "no data" as distinct from zero-filled counts in the JSONL
    # schema — matters for post-hoc cache-hit-rate analysis, which has to
    # divide by call count of *observed* usage, not all calls.
    if d.usage is not None:
        out["usage"] = d.usage.to_dict()
    return out


def _safe_json_default(obj: Any) -> Any:
    """Fallback encoder so an unexpected type in a payload doesn't kill the log."""
    if is_dataclass(obj):
        return asdict(obj)
    return repr(obj)


class SessionLogger:
    """Append-only JSONL session log.

    `path=None` yields a disabled logger — all methods no-op. Useful for
    tests or opt-out deployments. File creation uses `O_CREAT | O_NOFOLLOW`
    + `fchmod(0o600)` to mirror the pane-log hardening.

    Construction failures (permissions, symlink refusal, disk full, FUSE
    filesystem without chmod support) also degrade to disabled rather than
    crashing the agent — the "telemetry must never crash the primary loop"
    contract applies to setup too, not just writes.
    """

    def __init__(self, path: Path | None) -> None:
        self.path: Path | None = path
        self._file: TextIOWrapper | None = None
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Same hardening pattern as TmuxClient.ensure_pane_log — avoid
            # symlink redirect, ensure 0o600 on both create and reuse.
            try:
                fd = os.open(
                    path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW,
                    0o600,
                )
            except FileExistsError:
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW)
            os.fchmod(fd, 0o600)
            self._file = os.fdopen(fd, "a", encoding="utf-8")
        except Exception as e:
            # Fall back to disabled state. Surface *why* on stderr so a user
            # inspecting a run can tell replay is off vs failing silently.
            # Uses print (not logging) to match the CLI's existing UX.
            import sys as _sys

            print(
                f"tmuxllm: session log disabled ({type(e).__name__}: {e})",
                file=_sys.stderr,
            )
            self._file = None

    def _write(self, record_type: str, data: dict[str, Any]) -> None:
        """Serialise one envelope line. Swallow I/O errors — replay logs are
        telemetry; never crash the agent loop because the disk filled up.

        Atomicity: this runs on a single-threaded asyncio event loop, so the
        write+flush pair is serialised by the scheduler — another coroutine
        cannot interleave a second write between our write() and flush().
        The file is opened `O_APPEND` so each syscall is atomic-per-writer
        even across processes (the pid+token in the default path keeps
        parallel agents on distinct files regardless).
        """
        if self._file is None:
            return
        record = {"ts": time.time(), "type": record_type, "data": data}
        with contextlib.suppress(Exception):
            self._file.write(json.dumps(record, default=_safe_json_default) + "\n")
            self._file.flush()

    def log_event(self, ev: Event) -> None:
        self._write("event", _event_to_dict(ev))

    def log_decision(self, d: Decision) -> None:
        self._write("decision", _decision_to_dict(d))

    def log_dispatch(self, d: Decision, *, result: str) -> None:
        payload = _decision_to_dict(d)
        payload["result"] = result
        self._write("dispatch", payload)

    def log_llm_call(self, record: LLMCallRecord) -> None:
        """Append one `llm_call` JSONL record. One emitted per LLM round-trip
        (Reasoner streaming call, Compactor summariser call). Schema is the
        public surface of `LLMCallRecord.to_dict()` — downstream cost/replay
        tooling depends on it."""
        self._write("llm_call", record.to_dict())

    def log_bucket_release(self, release: BucketRelease) -> None:
        """Append one `bucket_release` JSONL record per bucket tip.

        Without this, the existing event/decision/dispatch records don't
        capture *why* the reasoner woke. The release's drips + cause +
        total_weight let post-hoc analysis answer "did the bucket tip on
        capacity or watchdog?" and "what was the score distribution?" —
        load-bearing for the kind-baseline tuning protocol in the plan's
        appendix.
        """
        self._write("bucket_release", release.to_dict())

    def close(self) -> None:
        if self._file is None:
            return
        with contextlib.suppress(Exception):
            self._file.close()
        self._file = None
