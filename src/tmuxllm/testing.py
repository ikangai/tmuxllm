from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any


@dataclass
class FakeToolCall:
    name: str
    args: dict[str, Any]

    def __post_init__(self) -> None:
        # Defensive copy: caller mutations must not leak into this call record.
        self.args = dict(self.args)


@dataclass
class FakeLLM:
    """Controllable LLM stand-in for tests. Each call to .stream consumes one
    response; the yielded chunks mimic a streaming tool-use completion."""

    responses: list[FakeToolCall]
    delay_s: float = 0.0
    last_tool_call: FakeToolCall | None = field(init=False, default=None)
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
            yield {"type": "tool_use", "name": call.name, "input": call.args}
            self.last_tool_call = call
        except asyncio.CancelledError:
            self.was_cancelled = True
            raise
