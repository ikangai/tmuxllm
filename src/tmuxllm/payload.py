from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from .state import AgentState
from .tmux import TmuxClient

# Capture depth defaults. The pane is the session history — defaults are sized
# to retain a typical noisy CLI run (build/test log ~500-1000 lines) without
# overflowing a small LLM context window.
DEFAULT_SCROLLBACK_LINES = 2_000
DEFAULT_MAX_ROLLING_SUMMARY_CHARS = 16_000
DEFAULT_MAX_SCROLLBACK_CHARS = 65_536
DEFAULT_MAX_PANE_LOG_CHARS = 65_536

# Overlap-compression threshold: scrollback must be at least this many
# characters before we swap it for a reference marker. Below this, the
# marker costs about as many tokens as the content itself and the noise
# isn't worth it. 256 bytes ≈ 4 lines of shell output — well under the
# point where real savings kick in on a long session.
MIN_COMPRESSIBLE_OVERLAP_CHARS = 256


def compress_scrollback_against_pane_log(scrollback: str, pane_log: str) -> str:
    """Return a compact replacement for `scrollback` when it's a byte-suffix
    of `pane_log` (design: diff-compressed snapshots for large payloads).

    Rationale: tmux's `capture-pane -S -N` (scrollback) and the persistent
    `pipe-pane` log (pane_log) both carry plain-text pane output. On a
    long-running session they overlap substantially — shipping both verbatim
    in every LLM call wastes up to 64 KB of duplicate tokens. When the overlap
    is a literal suffix, we can replace scrollback with a terse pointer;
    the LLM still sees the bytes via the `pane_log` field.

    The check is intentionally conservative (exact suffix match, not a
    generalised substring search): false positives would silently lose
    pane history that the LLM may need. When in doubt, return the input
    unchanged — the uncompressed path is always correct.
    """
    if not scrollback or not pane_log:
        return scrollback
    if len(scrollback) > len(pane_log):
        return scrollback  # scrollback reaches further back than pane_log
    if len(scrollback) < MIN_COMPRESSIBLE_OVERLAP_CHARS:
        return scrollback  # overlap too small to bother marking
    if not pane_log.endswith(scrollback):
        return scrollback  # not a byte-identical suffix — keep full content
    return f"(last {len(scrollback)} chars identical to pane_log tail; see pane_log)"


class PayloadValidationError(ValueError):
    """Raised when build_rich_payload produces a payload that cannot be JSON-serialised."""


def _read_pane_log_tail(tmux: TmuxClient, pane: str, max_chars: int) -> str:
    # Gracefully skip retention when the tmux stand-in is a minimal duck type
    # (test fakes, adapters that don't set up pipe-pane).
    get_path = getattr(tmux, "pane_log_path", None)
    if get_path is None:
        return ""
    try:
        data = get_path(pane).read_bytes()
    except FileNotFoundError:
        return ""
    if len(data) > max_chars:
        data = data[-max_chars:]
    return data.decode(errors="replace")


@dataclass(frozen=True)
class ActionRecord:
    ts: float
    epoch: int
    tool: str
    args: dict[str, Any]


async def build_rich_payload(
    *,
    tmux: TmuxClient,
    pane: str,
    state: AgentState,
    action_history: list[ActionRecord],
    goal: str,
    scrollback_lines: int = DEFAULT_SCROLLBACK_LINES,
    max_rolling_summary_chars: int = DEFAULT_MAX_ROLLING_SUMMARY_CHARS,
    max_scrollback_chars: int = DEFAULT_MAX_SCROLLBACK_CHARS,
    max_pane_log_chars: int = DEFAULT_MAX_PANE_LOG_CHARS,
    compress_snapshots: bool = True,
) -> dict[str, Any]:
    """Materialise the 3-layer Rich observation payload for the reasoner.

    The pane IS the session history: scrollback depth (``scrollback_lines``)
    and char cap (``max_scrollback_chars``) default to values that cover a
    typical noisy CLI session — 2000 lines / 64K chars. Raise them for busier
    agents; lower them only if the model context is constrained.

    Text fields are tail-truncated to keep payload size bounded; the tail
    (most-recent content) is retained.

    Alt-screen TUIs (``less``, ``vim``, ``htop``) overwrite the visible pane
    and their content is NOT in tmux scrollback after exit. The payload
    therefore includes a ``pane_log`` field populated from a ``pipe-pane``
    retention log maintained by :class:`TmuxClient`, so TUI output is
    recoverable by the reasoner.
    """
    if scrollback_lines < 0:
        raise ValueError(f"scrollback_lines must be >= 0, got {scrollback_lines}")

    # Snapshot mutable state BEFORE any await so concurrent pushes don't
    # land in this payload's recent_events / epoch.
    epoch = state.epoch
    events_snapshot = state.recent_events()
    rolling = state.rolling_summary

    # Run the three tmux calls concurrently (~3x faster than sequential).
    visible, scrollback, cmd = await asyncio.gather(
        tmux.capture_pane(pane, ansi=True),
        tmux.capture_pane(pane, scrollback=scrollback_lines),
        tmux.current_command(pane),
    )

    # Read the pane retention log (pipe-pane sink). This is the authoritative
    # "pane is history" fallback — captures alt-screen TUI output that tmux's
    # own scrollback loses on TUI exit.
    pane_log = _read_pane_log_tail(tmux, pane, max_pane_log_chars)

    scrollback_field = scrollback[-max_scrollback_chars:]
    if compress_snapshots:
        scrollback_field = compress_scrollback_against_pane_log(scrollback_field, pane_log)

    payload = {
        "goal": goal,
        "rolling_summary": rolling[-max_rolling_summary_chars:],
        "recent_events": [
            {"ts": e.ts, "tier": e.tier.value, "kind": e.kind.value, "payload": e.payload}
            for e in events_snapshot
        ],
        "current_observation": {
            "epoch": epoch,
            "visible": visible,
            "scrollback": scrollback_field,
            "pane_log": pane_log,
            "current_command": cmd,
        },
        "action_history": [
            {"ts": a.ts, "epoch": a.epoch, "tool": a.tool, "args": a.args}
            for a in action_history[-5:]
        ],
    }

    # Guard the LiteLLM boundary: the payload must be JSON-serialisable.
    try:
        json.dumps(payload)
    except TypeError as e:
        raise PayloadValidationError(f"payload contains non-JSON-safe value: {e}") from e

    return payload
