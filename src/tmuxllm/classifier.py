from .events import Kind, Tier

_HIGH = {
    Kind.CMD_CHANGE,
    Kind.PROMPT_READY,
    Kind.TOOL_STARTED,
    Kind.MODE_CHANGE,
    Kind.BELL,
    Kind.PATTERN_MATCH,
    Kind.SILENCE,
    Kind.PANE_DEAD,
}


def classify_tier(kind: Kind, payload: dict) -> Tier:
    if kind in _HIGH:
        return Tier.HIGH
    if kind is Kind.ACTIVITY:
        rate = payload.get("rate_hz", 0)
        if rate > 10:
            return Tier.NOISE
        return Tier.LOW
    return Tier.LOW
