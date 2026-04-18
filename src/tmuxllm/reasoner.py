from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .gates import wait_for_settling
from .llm import LLMStream, ToolCall
from .state import AgentState
from .tools import TOOL_SCHEMAS

_VALID_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in TOOL_SCHEMAS)


@dataclass(frozen=True)
class Decision:
    tool_call: ToolCall
    reasoning_epoch: int


@dataclass
class Reasoner:
    llm: LLMStream
    state: AgentState
    build_payload: Callable[[], Awaitable[dict]]
    system_prompt: str
    settling_window_s: float = 0.3

    def __post_init__(self) -> None:
        if not isinstance(self.llm, LLMStream):
            raise TypeError(
                f"llm must implement the LLMStream protocol, got {type(self.llm).__name__}"
            )

    def _resolve_tool(self, chunk: dict, current: ToolCall | None) -> ToolCall | None:
        """Pull a ToolCall out of a chunk, or keep the current one."""
        if chunk.get("type") != "tool_use":
            return current
        name = chunk["name"]
        if name not in _VALID_TOOL_NAMES:
            return ToolCall(
                name="observe",
                args={"note": f"LLM proposed unknown tool: {name!r}"},
            )
        return ToolCall(name=name, args=chunk["input"])

    async def reason_once(self) -> Decision:
        """Single reasoning cycle without mid-stream cancellation."""
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": json.dumps(obs)},
        ]
        tool_call: ToolCall | None = None
        async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
            tool_call = self._resolve_tool(chunk, tool_call)
        if tool_call is None:
            tool_call = ToolCall(name="observe", args={"note": "no tool selected"})
        return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)

    async def reason_once_cancellable(self) -> Decision | None:
        """Reason with mid-stream abort: if a HIGH event lands after this cycle
        started (state.epoch > reasoning_epoch), tear down the LLM call and
        return None. The caller (reason_loop) restarts from the settling gate.

        Uses a concurrent watcher task so cancellation propagates into long
        awaits inside the LLM stream (e.g. the HTTP read), not just chunk
        boundaries.
        """
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": json.dumps(obs)},
        ]
        tool_call: ToolCall | None = None

        async def consume() -> None:
            nonlocal tool_call
            async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
                tool_call = self._resolve_tool(chunk, tool_call)

        async def watch_interrupt() -> None:
            """Return when a HIGH event lands for a newer epoch.

            state.push is the only caller of state.interrupt.set, and it bumps
            epoch before setting — so a set flag always implies epoch advanced.
            One wait is enough; no re-check loop needed.
            """
            if self.state.epoch > reasoning_epoch:
                return
            await self.state.interrupt.wait()

        consume_task = asyncio.create_task(consume())
        watch_task = asyncio.create_task(watch_interrupt())

        done, pending = await asyncio.wait(
            [consume_task, watch_task],
            return_when=asyncio.FIRST_COMPLETED,
        )

        # Tear down whichever task is still running.
        for t in pending:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass

        # Priority: if consume completed (normally or with error), use it —
        # even if watch also completed in the same scheduling tick. Otherwise
        # only watch completed, which means we cancelled consume above.
        if consume_task in done:
            if exc := consume_task.exception():
                raise exc
            if tool_call is None:
                tool_call = ToolCall(name="observe", args={"note": "no tool selected"})
            return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)
        return None

    async def reason_loop(
        self,
        *,
        on_decision: Callable[[Decision], Awaitable[None] | None],
        terminate_on_done: bool = True,
    ) -> None:
        """Loop: wait for settling → reason → dispatch → repeat.

        Returns when a `done` decision is dispatched (if terminate_on_done).
        An `observe` decision does NOT terminate — it just continues watching.
        A cancelled cycle (None decision) restarts from the settling gate.
        """
        while True:
            await wait_for_settling(
                self.state.interrupt,
                self.settling_window_s,
                priority=self.state.priority,
            )
            decision = await self.reason_once_cancellable()
            if decision is None:
                continue
            result = on_decision(decision)
            if inspect.isawaitable(result):
                await result
            if decision.tool_call.name == "wait":
                # Suspend until a HIGH event lands rather than spinning the
                # reasoner every settling window. Without this, `wait` is a
                # near-no-op and the model gets re-prompted ~3×/s on silent
                # long-running commands, leading to impatient SIGINTs. Cap
                # with a safety timeout so a missed event can't deadlock.
                try:
                    await asyncio.wait_for(self.state.interrupt.wait(), timeout=10.0)
                except TimeoutError:
                    pass
                continue
            if decision.tool_call.name == "observe":
                continue
            if terminate_on_done and decision.tool_call.name == "done":
                return
