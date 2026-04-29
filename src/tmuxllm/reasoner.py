from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import ClassVar

from .gates import wait_for_settling
from .llm import LLMCallRecord, LLMCallSink, LLMStream, ToolCall, UsageStats
from .state import AgentState
from .tools import TOOL_SCHEMAS

_VALID_TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in TOOL_SCHEMAS)


@dataclass(frozen=True)
class Decision:
    tool_call: ToolCall
    reasoning_epoch: int
    # Token usage for this decision (summed across parser retries). None when
    # the provider didn't report usage — distinguishable from a genuine
    # zero-token call, which shouldn't happen in practice.
    usage: UsageStats | None = None


@dataclass
class Reasoner:
    llm: LLMStream
    state: AgentState
    build_payload: Callable[[], Awaitable[dict]]
    system_prompt: str
    settling_window_s: float = 0.3
    # Small local models (via OpenAI-dialect providers) intermittently stream
    # unparseable JSON for tool arguments. The LiteLLM adapter falls back to
    # {"_raw": <bytes>}; this knob controls how many re-asks we make before
    # degrading to `observe` (design §8 known risk #4). Default 1 = 2 total
    # attempts — enough to let a model self-correct once without blowing up
    # latency on reliable providers.
    max_parser_retries: int = 1
    # Enable the Anthropic-style prompt-cache cut point (design §6). With
    # this on, the user message is split into a stable block (goal +
    # rolling_summary, marked `cache_control: {"type": "ephemeral"}`) and
    # a churning block (recent_events + current_observation + action_history).
    # Anthropic's caching rules: placing `cache_control` on the last stable
    # block implicitly includes TOOLS + SYSTEM + earlier content in the
    # cached prefix. That cache hit only counts once the prefix crosses the
    # model's minimum cache size (1024 tokens on Sonnet/Haiku, 2048 on
    # Opus) — smaller prefixes are a silent no-op. Off by default so
    # non-Anthropic providers keep the simpler string-content shape.
    # Only enable alongside `tool_dialect=anthropic`; OpenAI-dialect
    # transport either strips `cache_control` (vanilla OpenAI) or routes
    # non-deterministically through OpenRouter — the combination is
    # unsupported (see README §Providers).
    prompt_caching: bool = False
    # Per-LLM-call telemetry sink. When set, every streaming round-trip
    # emits an LLMCallRecord with timing + usage so callers can attribute
    # spend by component (reasoner vs. compactor) and identify candidates
    # for cheaper-model swaps. None → no telemetry, zero overhead.
    on_llm_call: LLMCallSink | None = None
    # Model identifier for the LLMCallRecord. Plumbed explicitly because
    # LLMStream is a Protocol — implementations (LiteLLMClient, ClaudeCLI
    # Client) carry a `.model` attribute but the Protocol can't promise it.
    # Empty string → no model attribution in trace records (acceptable
    # default; tests that don't care can leave it).
    model: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.llm, LLMStream):
            raise TypeError(
                f"llm must implement the LLMStream protocol, got {type(self.llm).__name__}"
            )
        if self.max_parser_retries < 0:
            raise ValueError(f"max_parser_retries must be >= 0, got {self.max_parser_retries}")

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

    def _is_malformed(self, tc: ToolCall) -> bool:
        """True if the tool's args couldn't be JSON-parsed upstream.

        llm.py's LiteLLM adapter emits {"_raw": <unparsed>} when the streamed
        arguments fail json.loads — typical with small local models.
        """
        return "_raw" in tc.args

    def _retry_messages(self, tc: ToolCall) -> list[dict]:
        """Messages appended to the history for a parser retry.

        The LLM needs to see both that it just malformed a call AND the raw
        bytes, otherwise it tends to re-emit the same garbage.

        Content is plain strings even when `prompt_caching=True`: Anthropic
        accepts string and list-of-blocks content on a per-message basis,
        so mixing the two across messages is legal — and retries are rare
        enough that adding another cache marker wouldn't pay back.
        """
        raw = tc.args.get("_raw", "")
        raw_preview = raw if isinstance(raw, str) else repr(raw)
        if len(raw_preview) > 500:
            raw_preview = raw_preview[:500] + "…"
        return [
            {
                "role": "assistant",
                "content": (
                    f"[tried to call {tc.name} but emitted malformed JSON arguments: "
                    f"{raw_preview!r}]"
                ),
            },
            {
                "role": "user",
                "content": (
                    "Your previous tool call had malformed JSON arguments. Emit the "
                    "tool call again with valid, parseable JSON matching the tool's "
                    "input_schema. Do not repeat the malformed text."
                ),
            },
        ]

    def _finalize(self, tc: ToolCall | None) -> ToolCall:
        """Turn the raw stream outcome into a safe, dispatchable ToolCall."""
        if tc is None:
            return ToolCall(name="observe", args={"note": "no tool selected"})
        if not self._is_malformed(tc):
            return tc
        raw_preview = str(tc.args.get("_raw", ""))[:200]
        return ToolCall(
            name="observe",
            args={
                "note": (
                    f"malformed tool call after {self.max_parser_retries + 1} "
                    f"attempts: {raw_preview!r}"
                ),
            },
        )

    # Keys that belong to the cacheable prefix (design §6): goal and the
    # rolling summary change slowly (goal never, rolling_summary only on
    # eviction/Haiku compression). Everything else — recent events, current
    # observation, action history — churns every call.
    #
    # ClassVar so `@dataclass` treats this as a class-level constant rather
    # than a per-instance field. Implicit correctness contract: the cached
    # prefix also covers TOOL_SCHEMAS (a module-level constant) and
    # system_prompt (passed once at construction). If either becomes
    # per-cycle dynamic, the cache hit rate silently drops to zero — add a
    # regression test before making that change.
    _CACHEABLE_KEYS: ClassVar[frozenset[str]] = frozenset({"goal", "rolling_summary"})

    def _build_messages(self, obs: dict) -> list[dict]:
        """Turn a Rich-payload observation into the LiteLLM messages list.

        Two shapes:

        - `prompt_caching=False` (default): system + user-as-JSON-string.
          Preserves the Phase-0 shape all non-Anthropic providers expect.

        - `prompt_caching=True`: system + user with a *list* of content
          blocks. First block holds the stable portion (cacheable via
          Anthropic `cache_control: {"type": "ephemeral"}`); second holds
          the churning portion. Each block is self-describing JSON — the
          cache affects billing and latency only; the LLM always receives
          both blocks in the same request.
        """
        if not self.prompt_caching:
            return [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": json.dumps(obs)},
            ]
        stable = {k: obs[k] for k in self._CACHEABLE_KEYS if k in obs}
        churning = {k: v for k, v in obs.items() if k not in self._CACHEABLE_KEYS}
        return [
            {"role": "system", "content": self.system_prompt},
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(stable),
                        "cache_control": {"type": "ephemeral"},
                    },
                    {"type": "text", "text": json.dumps(churning)},
                ],
            },
        ]

    async def _consume_stream(
        self,
        messages: list[dict],
    ) -> tuple[ToolCall | None, UsageStats | None]:
        """Run one LLM streaming call and return (ToolCall, usage).

        Usage is the last-observed usage chunk in the stream (OpenAI-compat
        and Anthropic both emit it once at the tail; taking the last value
        avoids double-counting if any provider ever streams deltas). None
        when the provider didn't report usage.

        Emits an `LLMCallRecord` to `self.on_llm_call` (when set) once the
        stream terminates — both on success and on exception. Telemetry
        must never crash the loop, so the sink is invoked under
        `contextlib.suppress(Exception)`.
        """
        tool_call: ToolCall | None = None
        usage: UsageStats | None = None
        ts = time.time()
        t0 = time.monotonic()
        ok = True
        error: str | None = None
        try:
            async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
                if chunk.get("type") == "usage":
                    usage = chunk["usage"]
                    continue
                tool_call = self._resolve_tool(chunk, tool_call)
        except BaseException as e:
            ok = False
            error = f"{type(e).__name__}: {e}"
            raise
        finally:
            self._emit_call_record(ts=ts, t0=t0, usage=usage, ok=ok, error=error)
        return tool_call, usage

    def _emit_call_record(
        self,
        *,
        ts: float,
        t0: float,
        usage: UsageStats | None,
        ok: bool,
        error: str | None,
    ) -> None:
        """Push one LLMCallRecord to the configured sink. No-op when no
        sink is set. Sink exceptions are swallowed — telemetry is best-
        effort and must not bubble into the agent loop."""
        if self.on_llm_call is None:
            return
        record = LLMCallRecord(
            ts=ts,
            component="reasoner",
            model=self.model,
            elapsed_s=time.monotonic() - t0,
            usage=usage if usage is not None else UsageStats(),
            ok=ok,
            error=error,
        )
        with contextlib.suppress(Exception):
            self.on_llm_call(record)

    @staticmethod
    def _merge_usage(
        acc: UsageStats | None,
        new: UsageStats | None,
    ) -> UsageStats | None:
        """Sum usage across retry attempts. None + X = X (absence is sticky in
        one direction only: if any attempt reported usage, the total reflects it)."""
        if new is None:
            return acc
        if acc is None:
            return new
        return acc + new

    async def reason_once(self) -> Decision:
        """Single reasoning cycle without mid-stream cancellation."""
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages: list[dict] = self._build_messages(obs)
        tool_call: ToolCall | None = None
        usage: UsageStats | None = None
        for attempt in range(self.max_parser_retries + 1):
            tool_call, attempt_usage = await self._consume_stream(messages)
            usage = self._merge_usage(usage, attempt_usage)
            if tool_call is None or not self._is_malformed(tool_call):
                break
            if attempt == self.max_parser_retries:
                break
            messages = messages + self._retry_messages(tool_call)
        return Decision(
            tool_call=self._finalize(tool_call),
            reasoning_epoch=reasoning_epoch,
            usage=usage,
        )

    async def reason_once_cancellable(self) -> Decision | None:
        """Reason with mid-stream abort: if a HIGH event lands after this cycle
        started (state.epoch > reasoning_epoch), tear down the LLM call and
        return None. The caller (reason_loop) restarts from the settling gate.

        Uses a concurrent watcher task so cancellation propagates into long
        awaits inside the LLM stream (e.g. the HTTP read), not just chunk
        boundaries. The parser-retry loop races the same watcher across
        attempts so an interrupt during retry abandons the whole cycle.
        """
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages: list[dict] = self._build_messages(obs)

        async def watch_interrupt() -> None:
            """Return when a HIGH event lands for a newer epoch.

            state.push is the only caller of state.interrupt.set, and it bumps
            epoch before setting — so a set flag always implies epoch advanced.
            One wait is enough; no re-check loop needed.
            """
            if self.state.epoch > reasoning_epoch:
                return
            await self.state.interrupt.wait()

        watch_task = asyncio.create_task(watch_interrupt())
        try:
            tool_call: ToolCall | None = None
            usage: UsageStats | None = None
            for attempt in range(self.max_parser_retries + 1):
                # Short-circuit: if the watcher has already fired (interrupt
                # arrived between attempts, or was stale before we started),
                # don't spend another LLM round-trip on doomed work.
                if watch_task.done():
                    return None

                consume_task = asyncio.create_task(self._consume_stream(messages))
                done, _pending = await asyncio.wait(
                    [consume_task, watch_task],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # Priority: if consume completed (normally or with error), use
                # it — even if watch also landed in the same scheduling tick.
                if consume_task not in done:
                    consume_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await consume_task
                    return None

                if exc := consume_task.exception():
                    raise exc
                tool_call, attempt_usage = consume_task.result()
                usage = self._merge_usage(usage, attempt_usage)

                if tool_call is None or not self._is_malformed(tool_call):
                    break
                if attempt == self.max_parser_retries:
                    break
                messages = messages + self._retry_messages(tool_call)

            return Decision(
                tool_call=self._finalize(tool_call),
                reasoning_epoch=reasoning_epoch,
                usage=usage,
            )
        finally:
            if not watch_task.done():
                watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watch_task

    async def reason_loop(
        self,
        *,
        on_decision: Callable[[Decision], Awaitable[None] | None],
        terminate_on_done: bool = True,
    ) -> None:
        """Loop: wait for settling → reason → dispatch → repeat.

        Returns when a `done` decision is dispatched (if terminate_on_done).
        An `observe` or `wait` decision does NOT terminate — both fall
        through to the next settling wait. A cancelled cycle (None
        decision) also restarts from the gate.

        PANE_DEAD exit: if `state.pane_dead` is set (Sensor observed the
        pane die; design §8 known risk #5), this method synthesises a
        terminal `done(exit_status="error")` decision and returns
        unconditionally — there is nothing left to drive.

        Wake gate: `wait_for_settling` — wakes after `settling_window_s`
        of pane silence OR on a priority signal. Time-driven; the bucket
        accumulates drips alongside but does not gate the reasoner. The
        `wait_for_release`/sticky-watchdog wake-gate experiment
        (`docs/plans/2026-04-29-bucket-as-wake-gate.md`) was reverted
        after autoresearch showed <7 % call-count headroom and prompt
        caching weakened the cost-pressure case.
        """
        while True:
            await wait_for_settling(
                self.state.interrupt,
                self.settling_window_s,
                priority=self.state.priority,
            )
            # Check after the wake gate, before the LLM call. If the
            # pane died during the wait, short-circuit the LLM round-
            # trip (and its subsequent send_text → dead-pane TmuxError
            # that would crash the TaskGroup via agent.handle). The
            # sticky flag is safe against log eviction.
            if self.state.pane_dead:
                decision = Decision(
                    tool_call=ToolCall(
                        name="done",
                        args={
                            "summary": "pane died before task completion",
                            "exit_status": "error",
                        },
                    ),
                    reasoning_epoch=self.state.epoch,
                )
                result = on_decision(decision)
                if inspect.isawaitable(result):
                    await result
                return
            decision = await self.reason_once_cancellable()
            if decision is None:
                # Cycle was cancelled mid-LLM-call by a fresher epoch.
                # The settling gate will return immediately next iteration
                # because the interrupt is already armed by _tip.
                continue
            # Drain any pending release so the trajectory rides in exactly
            # one payload. build_rich_payload consumes inside its body,
            # but stub payloads in tests bypass that path. Idempotent —
            # a second consume returns None.
            self.state.consume_release()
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
