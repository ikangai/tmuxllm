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
    if raw is None:
        raise ValueError(f"profile at {path} is empty")
    if not isinstance(raw, dict):
        raise ValueError(f"profile at {path} must be a mapping, got {type(raw).__name__}")
    return Profile(**raw)
