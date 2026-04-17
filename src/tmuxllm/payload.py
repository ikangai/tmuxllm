from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from typing import Any

from .state import AgentState
from .tmux import TmuxClient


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
    scrollback_lines: int = 2_000,
    max_rolling_summary_chars: int = 16_000,
    max_scrollback_chars: int = 65_536,
    max_pane_log_chars: int = 65_536,
) -> dict[str, Any]:
    """Materialise the 3-layer Rich observation payload for the reasoner.

    Text fields are tail-truncated to keep payload size bounded; the tail
    (most-recent content) is retained.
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
