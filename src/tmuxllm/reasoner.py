from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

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

    def __post_init__(self) -> None:
        if not isinstance(self.llm, LLMStream):
            raise TypeError(
                f"llm must implement the LLMStream protocol, got {type(self.llm).__name__}"
            )

    async def reason_once(self) -> Decision:
        # Capture epoch BEFORE the payload + LLM awaits so later CAS checks
        # can detect events that arrived during reasoning.
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": json.dumps(obs)},
        ]
        tool_call: ToolCall | None = None
        async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
            if chunk.get("type") != "tool_use":
                continue
            name = chunk["name"]
            if name not in _VALID_TOOL_NAMES:
                # Hallucinated tool — fall through to observe fallback below.
                tool_call = ToolCall(
                    name="observe",
                    args={"note": f"LLM proposed unknown tool: {name!r}"},
                )
                continue
            tool_call = ToolCall(name=name, args=chunk["input"])
        if tool_call is None:
            tool_call = ToolCall(name="observe", args={"note": "no tool selected"})
        return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)
