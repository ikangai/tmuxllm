"""LiteLLM streaming client and canonical ToolCall shape used across Reasoner/Dispatcher."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncIterable, AsyncIterator, Mapping


async def _iter_with_chunk_timeout(
    stream: AsyncIterable[Any],
    chunk_timeout_s: float | None,
    total_timeout_s: float | None = None,
    *,
    label: str = "stream",
) -> AsyncIterator[Any]:
    """Yield chunks from `stream` with two safety nets.

    1. Per-chunk timeout (`chunk_timeout_s`): ends iteration if the gap
       between chunks exceeds N seconds. Catches mid-stream stalls.
    2. Total timeout (`total_timeout_s`): ends iteration once the
       cumulative wall time crosses N seconds, regardless of chunk
       activity. Catches the case where the provider keeps emitting
       keepalive / empty chunks every <chunk_timeout but never
       actually closes the stream.

    Either `None` disables that nail. On timeout, exits cleanly with
    a stderr log so a human watching the agent run knows why the
    stream ended. The downstream consumer sees end-of-stream and
    returns whatever chunks it had accumulated.
    """
    import sys as _sys  # noqa: PLC0415 — keep stderr access local
    import time as _time  # noqa: PLC0415

    started = _time.monotonic()
    chunk_count = 0

    if chunk_timeout_s is None and total_timeout_s is None:
        async for chunk in stream:
            yield chunk
        return

    aiter = stream.__aiter__()
    while True:
        if total_timeout_s is not None:
            elapsed = _time.monotonic() - started
            remaining = total_timeout_s - elapsed
            if remaining <= 0:
                print(
                    f"[{label}] total-stream timeout after "
                    f"{elapsed:.1f}s ({chunk_count} chunks) — ending stream",
                    file=_sys.stderr,
                    flush=True,
                )
                return
            per_call_timeout = remaining
            if chunk_timeout_s is not None:
                per_call_timeout = min(per_call_timeout, chunk_timeout_s)
        else:
            per_call_timeout = chunk_timeout_s

        try:
            chunk = await asyncio.wait_for(
                aiter.__anext__(),
                timeout=per_call_timeout,
            )
        except StopAsyncIteration:
            return
        except TimeoutError:
            elapsed = _time.monotonic() - started
            print(
                f"[{label}] chunk timeout after {elapsed:.1f}s "
                f"({chunk_count} chunks received) — ending stream",
                file=_sys.stderr,
                flush=True,
            )
            return
        chunk_count += 1
        yield chunk


class CreditError(RuntimeError):
    """Provider rejected the request for billing/credit reasons.

    Wraps the provider's diagnostic in a tmuxllm-typed exception so
    `run_agent` can return a clean
    `AgentResult(status="error", summary="insufficient credits: ...")`
    instead of letting a multi-layer LiteLLM stack trace bubble up to
    the calling agent.
    """


# Substrings that uniquely identify a credit/billing rejection across the
# providers tmuxllm currently supports. Matched case-insensitively against
# `str(exc)` — LiteLLM's wrapped exception text usually carries the
# provider's original diagnostic JSON, so substring matching is robust
# enough for the canonical "we ran out of money" cases.
_CREDIT_ERROR_NEEDLES: tuple[str, ...] = (
    "requires more credits",  # OpenRouter
    "credit balance is too low",  # Anthropic
    "exceeded your current quota",  # OpenAI / OpenAI-compat quota
    "402 payment required",  # generic HTTP 402
    "insufficient credits",  # generic
    "insufficient_quota",  # OpenAI error code
)


def _is_credit_error(exc: BaseException) -> bool:
    """Return True iff `exc`'s stringified form matches a known credit/
    billing-rejection signature. Used by `LiteLLMClient.stream` to remap
    the LiteLLM exception zoo onto a single typed `CreditError`."""
    msg = str(exc).lower()
    return any(needle in msg for needle in _CREDIT_ERROR_NEEDLES)


def _coerce_int(obj: object, key: str) -> int:
    """Read `key` from a dict or attribute-bearing object; treat missing/None as 0.

    LiteLLM's usage payload is sometimes a dict, sometimes a pydantic-ish
    object; missing fields come back as None on some providers rather than
    being absent. Normalise both shapes here so callers don't branch.
    """
    if isinstance(obj, dict):
        v = obj.get(key)
    else:
        v = getattr(obj, key, None)
    if v is None:
        return 0
    return int(v)


@dataclass(frozen=True)
class UsageStats:
    """Token counts for one LLM call (or aggregated across calls via __add__).

    Fields collapse the Anthropic-native and OpenAI-compat shapes into a
    single model:

      - `input_tokens`  — uncached input billed (`prompt_tokens` on OpenAI-compat,
        `input_tokens` on Anthropic native).
      - `output_tokens` — generated output (`completion_tokens` / `output_tokens`).
      - `cache_read_tokens` — prompt tokens served from prompt cache
        (`cache_read_input_tokens` on Anthropic; `prompt_tokens_details.cached_tokens`
        on OpenAI-compat). This is the metric that proves the Anthropic
        prompt-cache cut point (35c2608) is actually hitting cache.
      - `cache_creation_tokens` — tokens written to the cache on this call
        (Anthropic only; OpenAI-compat has no analogue).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    def __add__(self, other: object) -> UsageStats:
        # Return NotImplemented for non-UsageStats so Python raises a clean
        # TypeError instead of an AttributeError inside the body. Guards
        # against accidental `stats + None` at call sites that don't go
        # through `_merge_usage` (which handles None explicitly).
        if not isinstance(other, UsageStats):
            return NotImplemented
        return UsageStats(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_creation_tokens=self.cache_creation_tokens + other.cache_creation_tokens,
        )

    def __bool__(self) -> bool:
        """True iff any field is non-zero — lets callers skip no-op logging."""
        return bool(
            self.input_tokens
            or self.output_tokens
            or self.cache_read_tokens
            or self.cache_creation_tokens,
        )

    def to_dict(self) -> dict[str, int]:
        """Schema for the SessionLogger replay record; keys are load-bearing."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
        }

    @classmethod
    def from_usage_obj(cls, usage: object) -> UsageStats:
        """Build from a LiteLLM usage payload (dict OR pydantic-ish object).

        Tolerates the two shapes LiteLLM emits and coerces None → 0.
        Prefers Anthropic-native field names; falls back to OpenAI-compat.
        """
        input_toks = _coerce_int(usage, "input_tokens") or _coerce_int(usage, "prompt_tokens")
        output_toks = _coerce_int(usage, "output_tokens") or _coerce_int(usage, "completion_tokens")
        cache_read = _coerce_int(usage, "cache_read_input_tokens")
        if not cache_read:
            details = (
                usage.get("prompt_tokens_details")
                if isinstance(usage, dict)
                else getattr(usage, "prompt_tokens_details", None)
            )
            if details is not None:
                cache_read = _coerce_int(details, "cached_tokens")
        cache_create = _coerce_int(usage, "cache_creation_input_tokens")
        return cls(
            input_tokens=input_toks,
            output_tokens=output_toks,
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_create,
        )


@dataclass
class ToolCall:
    """A tool invocation produced by the LLM.

    Canonical shape used across the Reasoner, Dispatcher, and test doubles.
    Args are exposed as a read-only view to prevent accidental mutation
    after construction.
    """

    name: str
    args: Mapping[str, Any]

    def __post_init__(self) -> None:
        """Freeze args into a read-only MappingProxyType to prevent post-construction mutation."""
        # Defensive copy + read-only view so downstream code can't mutate.
        self.args = MappingProxyType(dict(self.args))


def _to_openai_tools(tools: list[dict]) -> list[dict]:
    """Rewrite Anthropic-shaped tools (`input_schema`) into OpenAI function-call shape."""
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t["input_schema"],
            },
        }
        for t in tools
    ]


def _update_tool_state(
    delta: object,
    tool_name: str | None,
    tool_args_buf: str,
) -> tuple[str | None, str]:
    """Absorb a delta's tool_calls into accumulators and return the updated pair."""
    for tc in getattr(delta, "tool_calls", None) or []:
        fn = getattr(tc, "function", None)
        if fn is None:
            continue
        if getattr(fn, "name", None):
            tool_name = fn.name
        if getattr(fn, "arguments", None):
            tool_args_buf += fn.arguments
    return tool_name, tool_args_buf


@runtime_checkable
class LLMStream(Protocol):
    """Duck-type contract: an object that streams dict chunks for a tool-use call."""

    def stream(
        self,
        *,
        messages: list[dict],
        tools: list[dict],
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield normalized dict chunks (text_delta, tool_use) for one LLM completion."""
        ...


@dataclass
class LiteLLMClient:
    """Thin async wrapper around LiteLLM's streaming tool-use API."""

    model: str
    api_base: str | None = None
    api_key: str | None = None
    timeout_s: float | None = None
    tool_dialect: str = "anthropic"
    max_tokens: int | None = None
    # Forwarded to OpenRouter as `extra_body={"provider": {"order": [...], ...}}`
    # — see Profile.provider_order. `None` = no preference.
    provider_order: list[str] | None = None
    # Per-chunk inactivity timeout for the streamed response. LiteLLM's
    # `timeout` kwarg covers request-headers latency, not the gap
    # *between* chunks once streaming starts. Real-world incident:
    # OpenRouter's Gemini endpoint completed a tool-call response in
    # 662 ms but the SSE iterator never terminated — LiteLLM appeared
    # to wait indefinitely for an upstream-side close that never came,
    # while the agent's heartbeat ticked up forever. Capping the gap
    # between chunks at 30 s detects that hang and gracefully ends the
    # stream with whatever was already received.
    stream_chunk_timeout_s: float | None = 30.0
    # Absolute cap on streaming consumption. Catches the failure mode
    # where a provider keeps emitting keepalive / empty chunks every
    # <chunk_timeout but never actually closes the stream — the
    # per-chunk timer keeps resetting and we'd loop forever. 60 s is
    # comfortable for typical agent decisions (a few hundred tokens
    # of output max). Long-form drafts that need more should override
    # via the profile's stream_total_timeout_s.
    stream_total_timeout_s: float | None = 60.0

    async def stream(
        self,
        *,
        messages: list[dict],
        tools: list[dict],
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream one completion, yielding `text_delta` and `tool_use` dicts."""
        # Import inside the method so importing this module doesn't require litellm
        # to be configured (e.g., for tests that never actually call out).
        import litellm  # noqa: PLC0415 — deliberately lazy

        # Anthropic dialect: native shape (with `input_schema`). OpenAI dialect
        # (OpenRouter/OpenAI/Ollama/LM Studio): rewrite — LiteLLM does not
        # translate `input_schema` for these backends and would silently forward
        # tools without argument schemas otherwise.
        wire_tools = _to_openai_tools(tools) if self.tool_dialect == "openai" else tools

        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "tools": wire_tools,
            "stream": True,
            # OpenAI-compat providers (OpenRouter, Ollama, LM Studio) omit
            # usage from streamed responses by default — opt in explicitly
            # so token-spend telemetry works. Anthropic-native streaming
            # always emits usage; the option is a silent no-op there.
            "stream_options": {"include_usage": True},
            "api_base": self.api_base,
            "api_key": self.api_key,
        }
        if self.timeout_s is not None:
            kwargs["timeout"] = self.timeout_s
        if self.max_tokens is not None:
            kwargs["max_tokens"] = self.max_tokens
        if self.provider_order:
            # OpenRouter routes by provider preference. `allow_fallbacks=True`
            # so a 429 on the preferred upstream falls back to the next one
            # rather than failing the whole call.
            kwargs["extra_body"] = {
                "provider": {
                    "order": self.provider_order,
                    "allow_fallbacks": True,
                },
            }

        # Diagnostic: log entry into acompletion so we can tell whether
        # a hang is in the request setup vs the chunk iteration. Only
        # active when TMUXLLM_LLM_DEBUG is set, so it doesn't noise
        # the normal CLI output.
        import os as _os  # noqa: PLC0415
        import sys as _sys  # noqa: PLC0415
        import time as _time  # noqa: PLC0415

        _debug = bool(_os.environ.get("TMUXLLM_LLM_DEBUG"))
        if _debug:
            _t0 = _time.monotonic()
            print(
                f"[llm:{self.model}] acompletion start",
                file=_sys.stderr,
                flush=True,
            )
        try:
            resp = await litellm.acompletion(**kwargs)
        except Exception as exc:
            if _is_credit_error(exc):
                raise CreditError(str(exc)) from exc
            raise
        if _debug:
            print(
                f"[llm:{self.model}] acompletion returned in {_time.monotonic() - _t0:.2f}s",
                file=_sys.stderr,
                flush=True,
            )

        # LiteLLM emits OpenAI-style streaming chunks even for Anthropic:
        # tool-call info arrives as `choices[0].delta.tool_calls[].function`
        # with name + arguments (a streamed JSON string). Accumulate and
        # re-emit as Anthropic-native {type:tool_use, name, input}.
        # If the upstream happens to yield dict chunks already (e.g. a test
        # stub), pass them through unchanged.
        tool_name: str | None = None
        tool_args_buf = ""

        _chunk_count = 0
        if _debug:
            print(
                f"[llm:{self.model}] starting chunk iteration "
                f"(chunk_timeout={self.stream_chunk_timeout_s}, "
                f"total_timeout={self.stream_total_timeout_s})",
                file=_sys.stderr,
                flush=True,
            )
        async for chunk in _iter_with_chunk_timeout(
            resp,
            self.stream_chunk_timeout_s,
            self.stream_total_timeout_s,
            label=f"llm:{self.model}",
        ):
            if _debug:
                _chunk_count += 1
                print(
                    f"[llm:{self.model}] chunk #{_chunk_count} at "
                    f"{_time.monotonic() - _t0:.2f}s: {type(chunk).__name__}",
                    file=_sys.stderr,
                    flush=True,
                )
            if isinstance(chunk, dict):
                yield chunk
                continue

            # Usage typically rides the final chunk (OpenAI-compat emits a
            # terminal chunk with empty choices + populated `usage`; Anthropic
            # attaches it to the message_delta). Yield any observed usage as
            # a dedicated chunk so the Reasoner can aggregate per cycle.
            usage_obj = getattr(chunk, "usage", None)
            if usage_obj is not None:
                yield {"type": "usage", "usage": UsageStats.from_usage_obj(usage_obj)}

            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            choice = choices[0]
            delta = getattr(choice, "delta", None)

            if delta is not None:
                text = getattr(delta, "content", None)
                if text:
                    yield {"type": "text_delta", "text": text}
                tool_name, tool_args_buf = _update_tool_state(delta, tool_name, tool_args_buf)

            # Emit tool_use whenever the model signals it's done (any
            # finish_reason value) AND we have an accumulated tool call.
            # Providers vary in the finish_reason they emit for tool
            # calls: OpenAI sends "tool_calls"; Anthropic via LiteLLM may
            # send "tool_use"; OpenRouter forwarding Gemini sends "stop"
            # because Gemini's native finish reason is STOP. The
            # accumulated tool_name is the authoritative signal that a
            # tool call landed; the finish_reason just tells us the
            # model is done streaming arguments. Trust both.
            if getattr(choice, "finish_reason", None) is not None and tool_name is not None:
                try:
                    parsed = json.loads(tool_args_buf) if tool_args_buf else {}
                except json.JSONDecodeError:
                    parsed = {"_raw": tool_args_buf}
                yield {"type": "tool_use", "name": tool_name, "input": parsed}
                tool_name = None
                tool_args_buf = ""

        # Stream-end safety net: if the iterator exits (naturally OR via
        # the chunk-timeout wrapper) while we still have an accumulated
        # tool call without a finish_reason ever arriving, emit it
        # anyway. The model produced a complete tool call; we just
        # didn't see the close signal. Without this, a wedged provider
        # that drops the [DONE] sentinel would lose the tool call entirely.
        if tool_name is not None:
            try:
                parsed = json.loads(tool_args_buf) if tool_args_buf else {}
            except json.JSONDecodeError:
                parsed = {"_raw": tool_args_buf}
            yield {"type": "tool_use", "name": tool_name, "input": parsed}


@dataclass(frozen=True)
class LLMCallRecord:
    """One LLM call's telemetry — for trace output and per-call cost analysis.

    Emitted at every LLM round-trip (Reasoner per-decision streams,
    Compactor's Haiku summariser invocations). Carries enough information
    to (a) attribute spend by component, (b) reconstruct a timeline by
    sorting on `ts`, and (c) feed `cost_per_token` for per-call pricing.

    `ok=False` indicates the provider raised. `usage` may still be all
    zeros (call failed before any tokens were billed) or partial (provider
    charged for the prefix it processed); record whatever the call site
    observed and let downstream tooling decide.
    """

    ts: float  # time.time() at call start; matches SessionLogger event timestamps
    component: str  # "reasoner" | "compactor" | (future)
    model: str
    elapsed_s: float
    usage: UsageStats
    ok: bool = True
    error: str | None = None

    def to_dict(self) -> dict:
        """Schema for the SessionLogger `llm_call` record. Keys are
        load-bearing for downstream replay/cost tooling."""
        out: dict = {
            "ts": self.ts,
            "component": self.component,
            "model": self.model,
            "elapsed_s": self.elapsed_s,
            "usage": self.usage.to_dict(),
            "ok": self.ok,
        }
        if self.error is not None:
            out["error"] = self.error
        return out


# Synchronous sink — emitted from inside the LLM call wrapper, so it
# must not block on I/O. SessionLogger writes are cheap (line-flushed
# JSONL); a CLI tracer that does heavier work should buffer in memory
# and dump on demand.
LLMCallSink = Callable[[LLMCallRecord], None]
