from __future__ import annotations

import asyncio
import contextlib
import os
import signal as _signal
from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from .reasoner import Decision
from .state import AgentState
from .tmux import TmuxClient
from .tools import NAMED_KEYS

_ALLOWED_KEYS: frozenset[str] = frozenset(NAMED_KEYS)


class DispatchResult(Enum):
    EXECUTED = "executed"
    STALE = "stale"
    DONE = "done"
    UNKNOWN_TOOL = "unknown_tool"


@runtime_checkable
class PaneExecutor(Protocol):
    async def send_text(self, text: str) -> None: ...
    async def send_key(self, key: str) -> None: ...
    async def send_line(self, text: str) -> None: ...
    async def send_signal(self, sig: str) -> None: ...


@dataclass
class Dispatcher:
    state: AgentState
    executor: PaneExecutor

    def __post_init__(self) -> None:
        if not isinstance(self.executor, PaneExecutor):
            raise TypeError(
                "executor must implement the PaneExecutor protocol, got "
                f"{type(self.executor).__name__}"
            )

    async def submit(self, decision: Decision) -> DispatchResult:
        if self.state.epoch > decision.reasoning_epoch:
            return DispatchResult.STALE
        tc = decision.tool_call
        try:
            match tc.name:
                case "send_text":
                    await self.executor.send_text(tc.args["text"])
                    return DispatchResult.EXECUTED
                case "send_key":
                    key = tc.args["key"]
                    # Defensive: the schema enum blocks typos for providers that
                    # honour JSON Schema, but OpenAI-dialect streaming doesn't
                    # always validate — don't pass attacker-controlled strings
                    # through to tmux's send-keys.
                    if key not in _ALLOWED_KEYS:
                        return DispatchResult.UNKNOWN_TOOL
                    await self.executor.send_key(key)
                    return DispatchResult.EXECUTED
                case "send_line":
                    await self.executor.send_line(tc.args["text"])
                    return DispatchResult.EXECUTED
                case "send_signal":
                    await self.executor.send_signal(tc.args["signal"])
                    return DispatchResult.EXECUTED
                case "wait" | "observe":
                    return DispatchResult.EXECUTED
                case "done":
                    return DispatchResult.DONE
                case _:
                    return DispatchResult.UNKNOWN_TOOL
        except KeyError:
            # Malformed args (missing required field). Treat as unroutable
            # rather than crashing the loop; the reasoner will re-try.
            return DispatchResult.UNKNOWN_TOOL


@dataclass
class TmuxPaneExecutor:
    """PaneExecutor backed by a real tmux pane.

    send_text: literal-mode typing via `tmux send-keys -l`. Does NOT submit —
    the LLM must follow with send_key('Enter') to execute a shell command.
    This replaces the old send_keys-with-trailing-\\r hack: text and key
    semantics are now cleanly separated (design §8 named-keys split).

    send_key: named tmux keys (Enter, Escape, arrows, F1-F12, ...). Routes
    through `tmux send-keys` without `-l` so names are interpreted.

    send_line: type `text` AND press Enter atomically. Convenience for
    smaller models that consistently forget the follow-up Enter and end
    up with their input sitting unsubmitted in the readline buffer
    (observed across gpt-oss-20b, qwen3.6-35b-a3b, minimax-m2.7 in the
    skill-authoring exercises documented in the skills-architecture plan
    doc). Sonnet / Gemini Flash Lite don't strictly need this — they
    can compose send_text + send_key Enter — but having it as a single
    primitive removes a class of "forgot Enter" failures without
    changing the dispatch semantics for models that work either way.

    send_signal: reads the tty's foreground process group (tpgid) via `ps`.
    If it's still the shell's own pid, there's nothing running to interrupt;
    otherwise killpg(tpgid, signum) targets the foreground pgroup only,
    leaving the shell alone.
    """

    tmux: TmuxClient
    pane: str
    shell_pid: int

    async def send_text(self, text: str) -> None:
        # Empty text would pass -l "" to tmux which errors; no-op instead.
        if not text:
            return
        await self.tmux.send_keys(self.pane, text)

    async def send_key(self, key: str) -> None:
        await self.tmux.send_named_key(self.pane, key)

    async def send_line(self, text: str) -> None:
        # Atomic type+Enter. Empty text is allowed — it submits a blank
        # line, equivalent to pressing Enter at a prompt (mirrors what a
        # human typing into a terminal would do). Implementation is just
        # send_text followed by send_key Enter; the value is in the
        # single-tool-call shape the LLM emits.
        if text:
            await self.tmux.send_keys(self.pane, text)
        await self.tmux.send_named_key(self.pane, "Enter")

    async def _read_tpgid(self, tty: str) -> int:
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-o",
            "tpgid=",
            "-t",
            tty.removeprefix("/dev/"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, _ = await proc.communicate()
        except asyncio.CancelledError:
            proc.kill()
            with contextlib.suppress(ProcessLookupError):
                await proc.wait()
            raise
        for line in out.decode().splitlines():
            try:
                return int(line.strip())
            except ValueError:
                continue
        return -1

    async def send_signal(self, sig: str) -> None:
        # Validate signal name up front so a bogus "FOO" (or a name that
        # resolves to a non-int attribute of `signal` like a helper function)
        # short-circuits before we shell out to `ps`.
        signum = getattr(_signal, sig, None)
        if not isinstance(signum, int):
            return
        tty = await self.tmux.pane_tty(self.pane)
        tpgid = await self._read_tpgid(tty)
        # tpgid <= 0 covers the -1 read-failure sentinel and the special
        # killpg(0, ...) "signal caller's pgroup" / killpg(-1, ...) "broadcast"
        # cases — both disastrous in an agent loop.
        if tpgid <= 0 or tpgid == self.shell_pid:
            return
        # Process can exit between the tpgid read and the killpg; swallow the
        # resulting ESRCH rather than crashing the dispatch loop.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(tpgid, signum)
