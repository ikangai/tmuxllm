from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from .llm import ToolCall, UsageStats

# Backward-compat alias. Production code should use ToolCall directly.
FakeToolCall = ToolCall


@dataclass
class FakeLLM:
    """Controllable LLM stand-in for tests. Each call to .stream consumes one
    response; the yielded chunks mimic a streaming tool-use completion.

    `usage`, if set, is emitted as a terminal `{"type": "usage"}` chunk on
    every stream call — same shape LiteLLMClient produces for real providers.
    """

    responses: list[ToolCall]
    delay_s: float = 0.0
    usage: UsageStats | None = None
    last_tool_call: ToolCall | None = field(init=False, default=None)
    was_cancelled: bool = field(init=False, default=False)
    _idx: int = field(init=False, default=0)

    async def stream(self, *, messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        if self._idx >= len(self.responses):
            raise RuntimeError("FakeLLM exhausted")
        call = self.responses[self._idx]
        self._idx += 1
        try:
            yield {"type": "text_delta", "text": "thinking..."}
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            # Convert MappingProxyType back to dict for the chunk shape.
            yield {"type": "tool_use", "name": call.name, "input": dict(call.args)}
            self.last_tool_call = call
            if self.usage is not None:
                yield {"type": "usage", "usage": self.usage}
        except asyncio.CancelledError:
            self.was_cancelled = True
            raise
