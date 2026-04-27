from __future__ import annotations

from dataclasses import dataclass
from importlib.resources import as_file, files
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
    tool_dialect: str = "anthropic"
    # Per-call output cap forwarded to the provider as `max_tokens`. Most
    # provider defaults are the model's full context window (e.g. 65536 for
    # gemini-3-flash); OpenRouter pre-authorizes that worst-case spend per
    # request, so a key with a modest per-key spending limit gets 402'd
    # before the call even runs. Single agent decisions almost never need
    # more than ~1k output tokens; cap at a reasonable headroom on profiles
    # where this matters. `None` = no cap (LiteLLM / provider default).
    max_tokens: int | None = None
    # Semantic-compaction fallback (design §7 (z)). When the rolling_summary
    # exceeds `haiku_fallback_trigger_chars`, the compactor invokes a small
    # model (typically Claude Haiku but any LiteLLM model works) to compress
    # it. `None` disables the fallback — deterministic compaction only.
    haiku_fallback_model: str | None = None
    haiku_fallback_trigger_chars: int = 8_000
    # OpenRouter provider routing — ordered list of upstream provider names
    # (e.g. ["DeepSeek", "DeepInfra"]). Forwarded as
    # `extra_body={"provider": {"order": [...], "allow_fallbacks": true}}`
    # on every LiteLLM call. Only meaningful for OpenRouter-targeted
    # profiles; ignored when api_base isn't OpenRouter. Use this when one
    # upstream is rate-limiting your key (e.g., DeepInfra throttling
    # without BYOK) and you want to prefer another. `None` = no preference.
    provider_order: list[str] | None = None
    # Per-LLM-call timeout in seconds. None disables timeout entirely
    # (a wedged provider hangs the agent indefinitely — bad UX, hard
    # to interrupt cleanly). 120s is a comfortable cap for routine
    # agent decisions; long-form drafts may need more. Real-world
    # incident: a single OpenRouter call hung indefinitely with no
    # response, the agent counted heartbeat ticks forever.
    request_timeout_s: float | None = 120.0
    # Per-chunk inactivity timeout for the streamed response. Catches
    # mid-stream stalls. None disables. See LiteLLMClient docstring
    # for the difference between this and request_timeout_s.
    stream_chunk_timeout_s: float | None = 30.0
    # Absolute wall-clock cap on streaming consumption. Catches
    # providers that keep trickling keepalive chunks but never close
    # the stream — the per-chunk timer keeps resetting indefinitely.
    # None disables (no upper bound on stream wall time).
    stream_total_timeout_s: float | None = 60.0


def load_profile(path: str | Path) -> Profile:
    raw = yaml.safe_load(Path(path).read_text())
    if raw is None:
        raise ValueError(f"profile at {path} is empty")
    if not isinstance(raw, dict):
        raise ValueError(f"profile at {path} must be a mapping, got {type(raw).__name__}")
    return Profile(**raw)


def resolve_profile(name_or_path: str) -> str:
    """Turn a short bundled name (`openrouter-sonnet`) or a filesystem path
    into an absolute yaml path. Raises FileNotFoundError when neither matches.
    """
    p = Path(name_or_path)
    if p.exists():
        return str(p.resolve())
    short = name_or_path.removesuffix(".yaml")
    bundled = files("tmuxllm.profiles").joinpath(f"{short}.yaml")
    with as_file(bundled) as path:
        if path.exists():
            return str(path)
    raise FileNotFoundError(
        f"profile {name_or_path!r} not found as a path or as a bundled profile "
        f"(tmuxllm/profiles/{short}.yaml)"
    )


def list_bundled_profiles() -> list[str]:
    """Return the short names of all profiles shipped inside the package."""
    root = files("tmuxllm.profiles")
    return sorted(p.name.removesuffix(".yaml") for p in root.iterdir() if p.name.endswith(".yaml"))
