import re
from dataclasses import dataclass

from .events import Kind, Tier


def classify_tier(kind: Kind, payload: dict) -> Tier:
    """Classify the event for the bucket-routing path.

    Post-revision (`docs/plans/2026-04-28-bucket-as-content-carrier.md`),
    the only meaningful return value is NOISE — everything else is "drip
    into the bucket." The structural `_HIGH` set is gone; per-Kind weight
    now lives in `bucket.score_change`'s `_KIND_BASELINE` table.

    Tier.LOW is the new default for non-NOISE events; the historical Tier
    enum is preserved (still used by the Sensor for legacy event payloads)
    but no longer routes a HIGH-tier bypass at the State level.
    """
    if kind is Kind.ACTIVITY:
        rate = payload.get("rate_hz", 0)
        if rate > 10:
            return Tier.NOISE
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


# Patterns that emit HIGH-tier wake-up events. The principle: emit when
# the LLM needs to STOP what it's doing — either because the pane is
# waiting on it (interactive) or because retrying won't help (blocked
# on something external). Settling completing naturally is fine for
# everything else; observation flow handles "here's what happened."
#
# Two structural categories:
#
# 1. INTERACTIVE — the pane is silently waiting for input. No command
#    is finishing on its own to signal settling, so wait_for_settling
#    would wait indefinitely without a wake-up: password prompts,
#    confirmation prompts, REPL / debugger prompts.
#
# 2. NEEDS-INTERVENTION — the last command failed for a reason that
#    retrying with variations won't fix: missing config, missing auth,
#    unreachable service. The pane *did* return to a shell prompt
#    (settling completes naturally), but without surfacing this signal
#    smaller models tend to mash variants of the same approach instead
#    of bailing with a diagnosis. Distinct from generic errors —
#    unrecoverable-without-external-help is a sharper category.
#
# Deliberately NOT included: generic `error:` / `fatal:` / plain
# `permission denied`. Those are observational state — the bytes appear
# in the pane, the LLM reads them in the next payload, decides what
# they mean. Adding them as events created the sticky-pattern loop
# bug (commits 0607938 + ffdd4d9). Reserve events for "the LLM cannot
# make progress without changing approach", not "something went wrong."
DEFAULT_PATTERNS: tuple[Pattern, ...] = (
    # --- Interactive ---
    Pattern(
        "password",
        re.compile(r"[Pp]assword:\s*$|[Pp]assword\s+for\s", re.MULTILINE),
        priority=True,  # echo window timeout — bypass settling
    ),
    Pattern("yn_prompt", re.compile(r"\[y/N\]|\[Y/n\]|\(y/n\)", re.IGNORECASE)),
    Pattern("gdb", re.compile(r"^\(gdb\)\s*$", re.MULTILINE)),
    Pattern("python_repl", re.compile(r"^>>>\s*$", re.MULTILINE)),
    # --- Needs-intervention ---
    # The agent's environment is missing something. Retrying the same
    # command — or variants — won't help; the user needs to install
    # the tool or supply the missing config. Captures: shell saying
    # "command not found", explicit "is not configured" / "not
    # configured" diagnostics, and the postfix-style "unable to use my
    # own hostname" (which surfaces config gaps in MTAs and similar
    # services).
    Pattern(
        "needs_config",
        re.compile(
            r"\bcommand not found\b"
            r"|\bis not configured\b"
            r"|\bnot configured\b"
            r"|\bunable to use my own hostname\b"
            r"|\bmissing required\b.*\b(env|environment|config)\b",
            re.IGNORECASE,
        ),
    ),
    # Authentication is the user's job, not the agent's. Don't try
    # variations of the credentials — bail with a clear diagnosis.
    Pattern(
        "auth_required",
        re.compile(
            r"\b401\s+unauthorized\b"
            r"|\bauthentication\s+required\b"
            r"|\binvalid\s+credentials\b"
            r"|\bauthentication\s+failed\b"
            r"|\blogin\s+required\b"
            r"|\bnot\s+authenticated\b"
            r"|\btoken\s+(?:has\s+)?expired\b",
            re.IGNORECASE,
        ),
    ),
    # Service / network unreachable. Sometimes recoverable (transient
    # blip), often not (DNS misconfig, service down). The LLM should
    # see this signal once and decide whether to retry or bail rather
    # than mashing the same connection.
    Pattern(
        "service_unavailable",
        re.compile(
            r"\bconnection\s+refused\b"
            r"|\bcould\s+not\s+resolve\s+host\b"
            r"|\bname\s+or\s+service\s+not\s+known\b"
            r"|\bno\s+route\s+to\s+host\b"
            r"|\bnetwork\s+is\s+unreachable\b",
            re.IGNORECASE,
        ),
    ),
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
