import re
from dataclasses import dataclass

from .events import Kind, Tier

_HIGH = {
    Kind.CMD_CHANGE,
    Kind.PROMPT_READY,
    Kind.TOOL_STARTED,
    Kind.MODE_CHANGE,
    Kind.ALT_SCREEN_CHANGE,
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
    # Priority patterns bypass the reasoner's (α) settling gate. Reserved for
    # time-sensitive matches like `sudo`'s Password: echo window (design §8).
    # Default False so adding a pattern is safe by default.
    priority: bool = False


@dataclass(frozen=True)
class PatternHit:
    name: str
    count: int
    sample: str
    priority: bool = False


DEFAULT_PATTERNS: tuple[Pattern, ...] = (
    Pattern(
        "password",
        re.compile(r"[Pp]assword:\s*$|[Pp]assword\s+for\s", re.MULTILINE),
        priority=True,
    ),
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
            matches = list(p.regex.finditer(text))
            if not matches:
                continue
            idx = matches[0].start()
            line_start = text.rfind("\n", 0, idx) + 1  # 0 if no preceding newline
            line_end = text.find("\n", idx)
            if line_end == -1:
                line_end = len(text)
            sample = text[line_start:line_end][:120]
            hits.append(
                PatternHit(name=p.name, count=len(matches), sample=sample, priority=p.priority)
            )
        return hits
