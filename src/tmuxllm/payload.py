from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .state import AgentState
from .tmux import TmuxClient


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
    scrollback_lines: int = 200,
    max_rolling_summary_chars: int = 16_000,
    max_scrollback_chars: int = 16_000,
) -> dict[str, Any]:
    """Materialise the 3-layer Rich observation payload for the reasoner.

    Text fields are tail-truncated to keep payload size bounded; the tail
    (most-recent content) is retained.
    """
    if scrollback_lines < 0:
        raise ValueError(f"scrollback_lines must be >= 0, got {scrollback_lines}")

    visible = await tmux.capture_pane(pane, ansi=True)
    scrollback = await tmux.capture_pane(pane, scrollback=scrollback_lines)
    cmd = await tmux.current_command(pane)

    payload = {
        "goal": goal,
        "rolling_summary": state.rolling_summary[-max_rolling_summary_chars:],
        "recent_events": [
            {"ts": e.ts, "tier": e.tier.value, "kind": e.kind.value, "payload": e.payload}
            for e in state.recent_events()
        ],
        "current_observation": {
            "epoch": state.epoch,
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
