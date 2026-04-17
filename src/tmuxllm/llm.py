from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol


class LLMStream(Protocol):
    def stream(
        self, *, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[dict[str, Any]]: ...


@dataclass
class LiteLLMClient:
    """Thin async wrapper around LiteLLM's streaming tool-use API."""

    model: str
    api_base: str | None = None
    api_key: str | None = None

    async def stream(
        self, *, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[dict[str, Any]]:
        # Import inside the method so importing this module doesn't require litellm
        # to be configured (e.g., for tests that never actually call out).
        import litellm

        resp = await litellm.acompletion(
            model=self.model,
            messages=messages,
            tools=[{"type": "function", "function": t} for t in tools],
            stream=True,
            api_base=self.api_base,
            api_key=self.api_key,
        )
        async for chunk in resp:
            yield chunk  # caller normalises provider-specific shape
