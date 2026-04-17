from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable

from .reasoner import Decision
from .state import AgentState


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

    async def submit(self, decision: Decision) -> DispatchResult:
        if self.state.epoch > decision.reasoning_epoch:
            return DispatchResult.STALE
        tc = decision.tool_call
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
