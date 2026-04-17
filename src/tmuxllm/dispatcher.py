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


class DispatchResult(Enum):
    EXECUTED = "executed"
    STALE = "stale"
    DONE = "done"
    UNKNOWN_TOOL = "unknown_tool"


@runtime_checkable
class PaneExecutor(Protocol):
    async def send_keys(self, keys: str) -> None: ...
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
                case "send_keys":
                    await self.executor.send_keys(tc.args["keys"])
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

    send_keys: if the text ends in \\r, split into a literal send + an Enter
    key-press so tmux's send-keys treats it as command submission rather than
    a bare carriage return character.

    send_signal: read the tty's foreground process group (tpgid) via `ps`.
    If it's still the shell's own pid, there's nothing running to interrupt;
    otherwise killpg(tpgid, signum) targets the foreground pgroup only,
    leaving the shell alone.
    """

    tmux: TmuxClient
    pane: str
    shell_pid: int

    async def send_keys(self, keys: str) -> None:
        # Some providers (notably Claude via OpenRouter's OpenAI-shaped
        # function-call JSON) emit the submit marker as the two-char literal
        # `\r` (backslash-r) instead of a real CR. Normalise both shapes to a
        # real CR here so the pane contract stays "trailing CR = submit".
        if keys.endswith(("\\r", "\\n")):
            keys = keys[:-2] + "\r"
        if keys.endswith(("\r", "\n")):
            literal = keys[:-1]
            if literal:
                await self.tmux.send_keys(self.pane, literal)
            await self.tmux.send_enter(self.pane)
        else:
            await self.tmux.send_keys(self.pane, keys)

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
