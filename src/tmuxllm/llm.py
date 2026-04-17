from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable


@dataclass
class ToolCall:
    """A tool invocation produced by the LLM. Canonical shape used across
    the Reasoner, Dispatcher, and test doubles. Args are exposed as a
    read-only view to prevent accidental mutation after construction."""

    name: str
    args: Mapping[str, Any]

    def __post_init__(self) -> None:
        # Defensive copy + read-only view so downstream code can't mutate.
        self.args = MappingProxyType(dict(self.args))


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

        # LiteLLM emits OpenAI-style streaming chunks even for Anthropic:
        # tool-call info arrives as `choices[0].delta.tool_calls[].function`
        # with name + arguments (a streamed JSON string). Accumulate and
        # re-emit as Anthropic-native {type:tool_use, name, input}.
        # If the upstream happens to yield dict chunks already (e.g. a test
        # stub), pass them through unchanged.
        tool_name: str | None = None
        tool_args_buf = ""

        async for chunk in resp:
            if isinstance(chunk, dict):
                yield chunk
                continue

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)

            if delta is not None:
                text = getattr(delta, "content", None)
                if text:
                    yield {"type": "text_delta", "text": text}

                tool_calls = getattr(delta, "tool_calls", None) or []
                for tc in tool_calls:
                    fn = getattr(tc, "function", None)
                    if fn is None:
                        continue
                    if getattr(fn, "name", None):
                        tool_name = fn.name
                    if getattr(fn, "arguments", None):
                        tool_args_buf += fn.arguments

            if getattr(choice, "finish_reason", None) == "tool_calls" and tool_name is not None:
                try:
                    parsed = json.loads(tool_args_buf) if tool_args_buf else {}
                except json.JSONDecodeError:
                    parsed = {"_raw": tool_args_buf}
                yield {"type": "tool_use", "name": tool_name, "input": parsed}
                tool_name = None
                tool_args_buf = ""
