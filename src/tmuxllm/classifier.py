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


# Patterns that emit HIGH-tier wake-up events. Reserved for *interactive*
# pane states — situations where no shell command is finishing on its own
# to signal settling completion, so the agent has to be woken up actively
# or it would wait indefinitely for a quiet pane.
#
# Deliberately NOT included: informational patterns like `error:` /
# `fatal:` / `permission denied`. Those are state, not event — the bytes
# appear in the pane and stay there. Normal settling lands on the
# returned shell prompt within the settling window; the next observation
# payload carries the error text verbatim; the LLM reads it and decides.
# We don't need a wake-up signal for "an error happened and the command
# already returned" — it's the LLM's job to interpret pane content. The
# previous design re-emitted these patterns at 10 Hz on sticky pane
# content, starving wait_for_settling and hanging the agent loop. Better
# to leave informational text to observation flow and reserve events for
# things that genuinely require a wake-up.
DEFAULT_PATTERNS: tuple[Pattern, ...] = (
    Pattern(
        "password",
        re.compile(r"[Pp]assword:\s*$|[Pp]assword\s+for\s", re.MULTILINE),
        priority=True,
    ),
    Pattern("yn_prompt", re.compile(r"\[y/N\]|\[Y/n\]|\(y/n\)", re.IGNORECASE)),
    Pattern("gdb", re.compile(r"^\(gdb\)\s*$", re.MULTILINE)),
    Pattern("python_repl", re.compile(r"^>>>\s*$", re.MULTILINE)),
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
