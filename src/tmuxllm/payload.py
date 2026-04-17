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


class PayloadValidationError(ValueError):
    """Raised when build_rich_payload produces a payload that cannot be JSON-serialised."""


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
) -> dict[str, Any]:
    """Materialise the 3-layer Rich observation payload for the reasoner.

    The pane IS the session history: scrollback depth (``scrollback_lines``)
    and char cap (``max_scrollback_chars``) default to values that cover a
    typical noisy CLI session — 2000 lines / 64K chars. Raise them for busier
    agents; lower them only if the model context is constrained.

    Text fields are tail-truncated to keep payload size bounded; the tail
    (most-recent content) is retained.

    Known limitation: alt-screen TUIs (``less``, ``vim``, ``htop``) overwrite
    the visible pane and their content is not in tmux scrollback after exit.
    Recovering that content requires active retention (e.g. ``pipe-pane``)
    which is outside this function's scope.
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
            "scrollback": scrollback[-max_scrollback_chars:],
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
