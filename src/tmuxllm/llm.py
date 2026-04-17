from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class LLMStream(Protocol):
    """Duck-type contract: an object that streams dict chunks for a tool-use call."""

    def stream(
        self, *, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[dict[str, Any]]: ...


@dataclass
class LiteLLMClient:
    """Thin async wrapper around LiteLLM's streaming tool-use API."""

    model: str
    api_base: str | None = None
    api_key: str | None = None
    timeout_s: float | None = None

    async def stream(
        self, *, messages: list[dict], tools: list[dict]
    ) -> AsyncIterator[dict[str, Any]]:
        # Import inside the method so importing this module doesn't require litellm
        # to be configured (e.g., for tests that never actually call out).
        import litellm

        # Pass tools in their native Anthropic shape (with input_schema).
        # LiteLLM's Anthropic handler detects native format via the
        # presence of "input_schema" and passes through; wrapping in the
        # OpenAI `{"type":"function","function":...}` shape would silently
        # drop our schemas because LiteLLM expects `parameters` there.
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": tools,
            "stream": True,
            "api_base": self.api_base,
            "api_key": self.api_key,
        }
        if self.timeout_s is not None:
            kwargs["timeout"] = self.timeout_s

        resp = await litellm.acompletion(**kwargs)
        async for chunk in resp:
            yield chunk  # caller normalises provider-specific shape
