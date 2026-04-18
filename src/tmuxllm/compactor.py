from __future__ import annotations

import asyncio
import contextlib
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from .events import Event, Kind
from .state import AgentState

# Summariser contract for the Haiku fallback (design §7 (z)).
# Takes the current rolling_summary, returns a compressed replacement.
# MUST return None (not raise) on any upstream failure — rate limit, auth,
# network — so the deterministic summary keeps growing until next attempt.
# Implementations are expected to be I/O-bound and may take seconds.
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
) -> Summariser:
    """Build a :data:`Summariser` that calls ``model`` via LiteLLM to compress
    a rolling summary.

    Designed to be failure-tolerant (returns ``None`` on any LiteLLM error):
    the compactor's contract is that semantic compression is best-effort and
    the deterministic summary always remains a safe fallback.
    """

    async def summarise(rolling: str) -> str | None:
        # Lazy import: keeps tmuxllm.compactor importable without LiteLLM
        # configured, and keeps test imports fast.
        import litellm  # noqa: PLC0415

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
        except Exception:
            return None
        try:
            content = resp.choices[0].message.content
        except (AttributeError, IndexError):
            return None
        # Some providers return structured content blocks instead of strings.
        # Treating non-string as failure avoids poisoning rolling_summary
        # with a repr() blob; caller keeps the deterministic version.
        if not isinstance(content, str):
            return None
        stripped = content.strip()
        return stripped or None

    return summarise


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
    _summarise_task: asyncio.Task[None] | None = field(
        init=False, default=None, repr=False
    )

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
        if len(self.state.rolling_summary) <= self.summariser_trigger_chars:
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
        # after the compressed prefix. Diverged prefix (unexpected) falls
        # back to the compressed text alone.
        current = self.state.rolling_summary
        if current.startswith(snapshot):
            tail = current[len(snapshot):]
            self.state.rolling_summary = new_stripped + tail
        else:
            self.state.rolling_summary = new_stripped

    async def _cancel_pending_summariser(self) -> None:
        task = self._summarise_task
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    def stop(self) -> None:
        self._stop.set()
