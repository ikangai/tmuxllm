from __future__ import annotations

import asyncio
import contextlib
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .events import Event, Kind
from .llm import LLMCallRecord, LLMCallSink, UsageStats
from .state import AgentState

# Summariser contract for the Haiku fallback (design §7 (z)).
# Takes the current rolling_summary, returns a compressed replacement.
# MUST return None (not raise) on any upstream failure — rate limit, auth,
# network — so the deterministic summary keeps growing until next attempt.
# Implementations are expected to be I/O-bound and may take seconds.
# Empty / whitespace-only returns are treated as failure too (the compactor
# keeps the deterministic summary); this conflates two cases ("LLM gave up"
# vs "nothing worth summarising") but the false-positive cost is one extra
# poll cycle of deterministic growth, which is negligible.
Summariser = Callable[[str], Awaitable[str | None]]

# System prompt for the Haiku fallback. Kept terse: the model's job is to
# compress, not to narrate. Preserving commands + exit codes + errors +
# decisions matches how the deterministic compactor condenses spans (see
# `compact_spans` below), so the rolling_summary stays coherent across
# layers even after semantic compression.
_HAIKU_SYSTEM_PROMPT = (
    "You compress an agent session summary into a shorter form. "
    "Preserve commands run, exit codes, errors, key decisions, and outcomes. "
    "Remove redundancy and filler. Output plain text, terse bullets, one per "
    "event span. Do NOT add commentary, apologies, or meta-text."
)


def compact_spans(evicted: list[Event]) -> str:
    """Summarise evicted events as one line per CMD_CHANGE-delimited span."""
    if not evicted:
        return ""
    spans: list[list[Event]] = []
    current: list[Event] = []
    for e in evicted:
        if e.kind is Kind.CMD_CHANGE and current:
            spans.append(current)
            current = []
        current.append(e)
    if current:
        spans.append(current)

    lines: list[str] = []
    for span in spans:
        cmd = next((e.payload.get("to") for e in span if e.kind is Kind.CMD_CHANGE), "?")
        start = span[0].ts
        regex_hits: Counter[str] = Counter()
        for e in span:
            if e.kind is Kind.PATTERN_MATCH:
                regex_hits[e.payload.get("name", "?")] += e.payload.get("count", 1)
        hits_str = ", ".join(f"{k} x{v}" for k, v in regex_hits.items())
        bits = [f"T-{int(start)}s", f"cmd={cmd}", f"events={len(span)}"]
        if hits_str:
            bits.append(f"regex_hits=[{hits_str}]")
        lines.append(" ".join(bits))
    return "\n".join(lines)


def make_haiku_summariser(
    model: str,
    *,
    api_base: str | None = None,
    api_key: str | None = None,
    timeout_s: float = 30.0,
    on_llm_call: LLMCallSink | None = None,
) -> Summariser:
    """Build a :data:`Summariser` that calls ``model`` via LiteLLM to compress
    a rolling summary.

    Designed to be failure-tolerant (returns ``None`` on any LiteLLM error):
    the compactor's contract is that semantic compression is best-effort and
    the deterministic summary always remains a safe fallback.

    When `on_llm_call` is provided, every invocation emits an LLMCallRecord
    with `component="compactor"`, the model identifier, and timing/usage
    pulled from the LiteLLM response — surfacing the otherwise-invisible
    background spend on long sessions.
    """

    async def summarise(rolling: str) -> str | None:
        # Lazy import: keeps tmuxllm.compactor importable without LiteLLM
        # configured, and keeps test imports fast.
        import litellm  # noqa: PLC0415

        ts = time.time()
        t0 = time.monotonic()
        usage = UsageStats()
        ok = True
        error: str | None = None
        try:
            resp = await litellm.acompletion(
                model=model,
                messages=[
                    {"role": "system", "content": _HAIKU_SYSTEM_PROMPT},
                    {"role": "user", "content": rolling},
                ],
                api_base=api_base,
                api_key=api_key,
                timeout=timeout_s,
            )
        except Exception as e:
            ok = False
            error = f"{type(e).__name__}: {e}"
            _emit_compactor_record(
                on_llm_call,
                ts=ts,
                t0=t0,
                model=model,
                usage=usage,
                ok=ok,
                error=error,
            )
            return None
        # Best-effort usage extraction. LiteLLM returns either a pydantic
        # model with `.usage` or a dict; UsageStats.from_usage_obj handles
        # both. Failure to parse usage must not break the summariser path —
        # the trace just shows zeros for that call.
        with contextlib.suppress(Exception):
            usage_obj = getattr(resp, "usage", None)
            if usage_obj is None and isinstance(resp, dict):
                usage_obj = resp.get("usage")
            if usage_obj is not None:
                usage = UsageStats.from_usage_obj(usage_obj)
        try:
            content = resp.choices[0].message.content
        except (AttributeError, IndexError):
            content = None
        # Some providers return structured content blocks instead of strings.
        # Treating non-string as failure avoids poisoning rolling_summary
        # with a repr() blob; caller keeps the deterministic version.
        if not isinstance(content, str):
            content = None
        stripped = content.strip() if content else ""
        result = stripped or None
        _emit_compactor_record(
            on_llm_call,
            ts=ts,
            t0=t0,
            model=model,
            usage=usage,
            ok=ok,
            error=error,
        )
        return result

    return summarise


def _emit_compactor_record(
    sink: LLMCallSink | None,
    *,
    ts: float,
    t0: float,
    model: str,
    usage: UsageStats,
    ok: bool,
    error: str | None,
) -> None:
    """Push one LLMCallRecord to the configured sink. No-op when no sink
    is set. Sink exceptions are swallowed — telemetry is best-effort
    and must not bubble into the compactor loop."""
    if sink is None:
        return
    record = LLMCallRecord(
        ts=ts,
        component="compactor",
        model=model,
        elapsed_s=time.monotonic() - t0,
        usage=usage,
        ok=ok,
        error=error,
    )
    with contextlib.suppress(Exception):
        sink(record)


@dataclass
class BackgroundCompactor:
    """Background coroutine that folds evicted events into a rolling summary.

    Two layers of compression:

    1. **Deterministic span-based** (always on): evicted events get grouped
       into `CMD_CHANGE`-delimited spans and emitted one line per span.
       Cheap, lossless on structured fields.
    2. **Semantic Haiku fallback** (optional, design §7 (z)): when the
       rolling summary exceeds ``summariser_trigger_chars``, the caller-
       supplied :data:`Summariser` is invoked in a background task to
       compress it. Never blocks the deterministic path or the reasoner.
       On failure → deterministic summary keeps growing; next tick retries.
    """

    state: AgentState
    max_age_s: float = 60.0
    poll_s: float = 1.0
    summariser: Summariser | None = None
    summariser_trigger_chars: int = 8_000
    _stop: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _summarise_task: asyncio.Task[None] | None = field(init=False, default=None, repr=False)
    # Back-off watermark: the rolling_summary length at which the last
    # summariser call completed. A subsequent trigger requires the summary
    # to grow strictly larger — otherwise a summary that legitimately
    # cannot be compressed below the trigger would re-spawn Haiku every
    # poll tick forever (W3 from the post-commit review).
    _last_summarised_len: int = field(init=False, default=0, repr=False)

    async def run(self) -> None:
        try:
            while not self._stop.is_set():
                evicted = list(self.state.evict_older_than(self.max_age_s))
                if evicted:
                    added = compact_spans(evicted)
                    if added:
                        sep = "\n" if self.state.rolling_summary else ""
                        self.state.rolling_summary += sep + added
                self._maybe_spawn_summariser()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self.poll_s)
                except TimeoutError:
                    pass
        finally:
            await self._cancel_pending_summariser()

    def _maybe_spawn_summariser(self) -> None:
        if self.summariser is None:
            return
        if self._summarise_task is not None and not self._summarise_task.done():
            return
        # Two conditions must both hold: summary exceeds the trigger AND
        # has grown since the last successful summarisation. The second
        # prevents the oscillation case where Haiku's output is still
        # over-trigger — without it we'd spawn a call every poll tick.
        summary_len = len(self.state.rolling_summary)
        if summary_len <= self.summariser_trigger_chars:
            return
        if summary_len <= self._last_summarised_len:
            return
        self._summarise_task = asyncio.create_task(self._summarise_once())

    async def _summarise_once(self) -> None:
        assert self.summariser is not None  # guaranteed by _maybe_spawn_summariser
        # Capture the input so we can later tell what portion of
        # rolling_summary the Haiku call actually compressed — a
        # deterministic append during the call must not be overwritten.
        snapshot = self.state.rolling_summary
        try:
            new = await self.summariser(snapshot)
        except Exception:
            # Belt-and-braces: make_haiku_summariser already swallows, but
            # external summarisers may not. Telemetry must never crash the
            # primary loop.
            return
        if new is None:
            return
        new_stripped = new.strip()
        if not new_stripped:
            return
        # Race reconciliation: if the deterministic compactor appended new
        # content while Haiku was running, preserve it as a trailing block
        # after the compressed prefix. Under today's single-writer invariant
        # the else branch is unreachable; leaving it inert (don't clobber an
        # unknown writer's work) is the defence-in-depth choice if a second
        # writer is ever introduced.
        current = self.state.rolling_summary
        if current.startswith(snapshot):
            tail = current[len(snapshot) :]
            self.state.rolling_summary = new_stripped + tail
        # else: diverged — someone else wrote; keep their version rather
        #       than clobber with our compressed-only text.
        self._last_summarised_len = len(self.state.rolling_summary)

    async def _cancel_pending_summariser(self) -> None:
        """Cancel an in-flight summariser, bounded by a short deadline.

        Some provider SDKs wrap HTTP I/O in `asyncio.to_thread`, which is
        NOT cancellable — the thread keeps running until the provider's
        own timeout fires (up to 30s via `make_haiku_summariser`'s
        default). The agent's TaskGroup shutdown path is normally
        sub-second; blocking it on that worst case is unacceptable, so
        we wait at most 2s for the cancellation to land and orphan the
        task if it refuses to die.

        `asyncio.wait` — unlike `wait_for` — doesn't re-cancel on timeout
        (we've already cancelled) and doesn't re-raise the task's
        exception, so a failed/cancelled summariser's exception doesn't
        surface during shutdown.
        """
        task = self._summarise_task
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait({task}, timeout=2.0)

    def stop(self) -> None:
        self._stop.set()
