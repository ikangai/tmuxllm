from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .llm import LLMStream
from .state import AgentState
from .testing import FakeToolCall  # shared tool-call shape (refactor target)
from .tools import TOOL_SCHEMAS


@dataclass(frozen=True)
class Decision:
    tool_call: FakeToolCall
    reasoning_epoch: int


@dataclass
class Reasoner:
    llm: LLMStream
    state: AgentState
    build_payload: Callable[[], Awaitable[dict]]
    system_prompt: str

    async def reason_once(self) -> Decision:
        # Capture epoch BEFORE the payload + LLM awaits so later CAS checks
        # can detect events that arrived during reasoning.
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": repr(obs)},
        ]
        tool_call: FakeToolCall | None = None
        async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
            if chunk.get("type") == "tool_use":
                tool_call = FakeToolCall(name=chunk["name"], args=chunk["input"])
        if tool_call is None:
            tool_call = FakeToolCall(name="observe", args={"note": "no tool selected"})
        return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)
