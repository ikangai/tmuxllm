from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Profile:
    model: str
    context_window: int
    tool_use_native: bool
    prompt_caching: bool
    settling_window_ms: int
    layer2_max_events: int
    layer2_max_age_s: int
    snapshot_scrollback_lines: int
    api_base: str | None = None
    api_key_env: str | None = None


def load_profile(path: str | Path) -> Profile:
    raw = yaml.safe_load(Path(path).read_text())
    return Profile(**raw)
