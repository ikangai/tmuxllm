from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Tier(Enum):
    HIGH = "high"
    LOW = "low"
    NOISE = "noise"


class Kind(Enum):
    ACTIVITY = "activity"  # raw alert-activity
    SILENCE = "silence"  # alert-silence (armed settling gate)
    BELL = "bell"  # alert-bell
    CMD_CHANGE = "cmd_change"  # pane_current_command changed
    PROMPT_READY = "prompt_ready"  # tpgid == shell.pid
    TOOL_STARTED = "tool_started"  # tpgid != shell.pid
    MODE_CHANGE = "mode_change"  # tty mode (raw/cooked) changed
    PATTERN_MATCH = "pattern_match"  # curated regex hit
    PANE_DEAD = "pane_dead"  # pane closed


@dataclass(order=True)
class Event:
    ts: float
    tier: Tier = field(compare=False)
    kind: Kind = field(compare=False)
    payload: dict[str, Any] = field(compare=False, default_factory=dict)
