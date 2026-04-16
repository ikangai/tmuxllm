import re
from dataclasses import dataclass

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


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern


@dataclass(frozen=True)
class PatternHit:
    name: str
    count: int
    sample: str


DEFAULT_PATTERNS: tuple[Pattern, ...] = (
    Pattern("password", re.compile(r"[Pp]assword:\s*$|[Pp]assword\s+for\s", re.MULTILINE)),
    Pattern("yn_prompt", re.compile(r"\[y/N\]|\[Y/n\]|\(y/n\)", re.IGNORECASE)),
    Pattern("gdb", re.compile(r"^\(gdb\)\s*$", re.MULTILINE)),
    Pattern("python_repl", re.compile(r"^>>>\s*$", re.MULTILINE)),
    Pattern("error", re.compile(r"\berror:\s", re.IGNORECASE)),
    Pattern("fatal", re.compile(r"\bfatal:\s", re.IGNORECASE)),
    Pattern("perm_denied", re.compile(r"[Pp]ermission denied")),
)


class PatternMatcher:
    def __init__(self, patterns: tuple[Pattern, ...]):
        self._patterns = patterns

    def scan(self, text: str) -> list[PatternHit]:
        hits: list[PatternHit] = []
        for p in self._patterns:
            matches = p.regex.findall(text)
            if matches:
                first = matches[0] if isinstance(matches[0], str) else matches[0][0]
                idx = text.find(first) if first else 0
                start = max(0, idx - 20)
                sample = text[start:].splitlines()[0][:120] if text[start:] else ""
                hits.append(PatternHit(name=p.name, count=len(matches), sample=sample))
        return hits
