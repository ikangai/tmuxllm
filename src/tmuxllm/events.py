from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Tier(Enum):
    HIGH = "high"
    LOW = "low"
    NOISE = "noise"


class Kind(Enum):
    ACTIVITY = "activity"  # raw pane output (pipe-pane trigger; was alert-activity)
    SILENCE = "silence"  # alert-silence (armed settling gate)
    BELL = "bell"  # alert-bell
    CMD_CHANGE = "cmd_change"  # pane_current_command changed
    PROMPT_READY = "prompt_ready"  # tpgid == shell.pid
    TOOL_STARTED = "tool_started"  # tpgid != shell.pid
    MODE_CHANGE = "mode_change"  # tty mode (raw/cooked) changed
    ALT_SCREEN_CHANGE = "alt_screen_change"  # pane entered/exited alternate-screen buffer
    PATTERN_MATCH = "pattern_match"  # curated regex hit
    PANE_DEAD = "pane_dead"  # pane closed
    # Visible pane content (post-capture-pane) changed since the previous
    # 100ms scan. Carries `chars_delta` so the bucket can later use this as
    # a real content-weight signal (instead of fixed per-Kind baselines).
    CONTENT_CHANGED = "content_changed"
    # Synthetic drip from the pipeline scan loop — guarantees the bucket
    # gets at least one drip per heartbeat-interval, so a totally silent
    # pane still produces a max_wait release within bounded time.
    HEARTBEAT = "heartbeat"


@dataclass
class Event:
    ts: float
    tier: Tier
    kind: Kind
    payload: dict[str, Any] = field(default_factory=dict)

    def __lt__(self, other: "Event") -> bool:
        # Sort by timestamp only; equality compares all fields (default).
        if not isinstance(other, Event):
            return NotImplemented
        return self.ts < other.ts
