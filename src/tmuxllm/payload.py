from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any

from .state import AgentState
from .tmux import TmuxClient

# Capture depth defaults. The pane is the session history — defaults are sized
# to retain a typical noisy CLI run (build/test log ~500-1000 lines) without
# overflowing a small LLM context window.
DEFAULT_SCROLLBACK_LINES = 2_000
DEFAULT_MAX_ROLLING_SUMMARY_CHARS = 16_000
DEFAULT_MAX_SCROLLBACK_CHARS = 65_536
DEFAULT_MAX_PANE_LOG_CHARS = 65_536

# Overlap-compression threshold: scrollback must be at least this many
# characters before we swap it for a reference marker. The marker shape
# lands at ~110 chars; 256 gives a ~2.3× savings with a comfort margin
# for the exact overlap length's digit-count. Below this, the marker
# is about as many tokens as the content it replaces and the payload
# just gets noisier without net benefit.
MIN_COMPRESSIBLE_OVERLAP_CHARS = 256

# CSI + 7-bit-C1 ANSI escape sequences. Covers the bulk of what `pipe-pane`
# captures from tmux (color/style attributes, cursor moves, prompt-redraw
# sequences). Enough to make a stripped pane_log match the plain text from
# `capture-pane` — doesn't need to be a full terminal emulator.
_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def _strip_pane_log_for_compare(raw: str) -> str:
    """Normalise a raw pane_log slice so it can be compared byte-wise with
    `capture-pane` output. Strips ANSI CSI + Fe escapes and `\\r` characters
    (terminals use CR for in-place line overwrites; `capture-pane` reports
    the post-overwrite rendered lines, so CR has no place in the comparison).
    Kept as a pure string transform — no terminal emulation."""
    return _ANSI_ESCAPE_RE.sub("", raw).replace("\r", "")


def compress_scrollback_against_pane_log(scrollback: str, pane_log: str) -> str:
    """Return a compact replacement for `scrollback` when it's a byte-suffix
    of the *normalised* `pane_log` tail (design: diff-compressed snapshots
    for large payloads).

    Rationale: tmux's `capture-pane -S -N` (scrollback) is rendered plain
    text. The persistent `pipe-pane` log (pane_log) is the raw byte stream
    including ANSI escapes and `\\r` characters. They carry the same
    content but not at a byte-identical level — so before suffix-checking
    we strip ANSI + CR from a copy of pane_log. On a long-running session
    the overlap is substantial; shipping both fields verbatim wastes up to
    64 KB of duplicate tokens per LLM call.

    When compression fires, scrollback is replaced with a marker; the raw
    pane_log field stays unchanged in the payload (TUI-recovery relies on
    the raw bytes). The marker shape (`<COMPRESSED: ...>`) is unambiguous
    and referenced by the default system prompt.

    The check is intentionally conservative (exact suffix match on the
    normalised pane_log, not a generalised substring / LCS search): false
    positives would silently lose pane history the LLM may need. When in
    doubt, return scrollback unchanged — uncompressed is always correct.
    """
    if not scrollback or not pane_log:
        return scrollback
    if len(scrollback) < MIN_COMPRESSIBLE_OVERLAP_CHARS:
        return scrollback  # overlap too small to bother marking
    # Normalise only the tail we care about — no point ANSI-stripping
    # the whole 64 KB when we only need the last `len(scrollback)` chars
    # of the comparison domain. We strip a generously sized tail so control
    # sequences crossing the boundary don't split mid-escape.
    stripped_tail = _strip_pane_log_for_compare(pane_log[-(len(scrollback) * 2 + 64) :])
    if len(scrollback) > len(stripped_tail):
        return scrollback  # scrollback reaches further back than pane_log
    if not stripped_tail.endswith(scrollback):
        return scrollback
    return (
        f"<COMPRESSED: last {len(scrollback)} chars identical to the ANSI-"
        f"stripped tail of current_observation.pane_log>"
    )


class PayloadValidationError(ValueError):
    """Raised when build_rich_payload produces a payload that cannot be JSON-serialised."""


def _read_pane_log_tail(tmux: TmuxClient, pane: str, max_chars: int) -> str:
    # Gracefully skip retention when the tmux stand-in is a minimal duck type
    # (test fakes, adapters that don't set up pipe-pane).
    get_path = getattr(tmux, "pane_log_path", None)
    if get_path is None:
        return ""
    try:
        data = get_path(pane).read_bytes()
    except FileNotFoundError:
        return ""
    if len(data) > max_chars:
        data = data[-max_chars:]
    return data.decode(errors="replace")


@dataclass(frozen=True)
class ActionRecord:
    ts: float
    epoch: int
    tool: str
    args: dict[str, Any]


# Threshold for the repetition warning. Triggered when the same
# (tool, args) tuple appears at least this many times in the last
# `_REPETITION_WINDOW` actions. Picked so legitimate retries (e.g.
# typing characters of a heredoc) don't trigger but a confused
# behavioral loop (LLM mashing 'q' against an unrecognised pane
# state) does. Real-use trigger: gemini-flash-lite hit `man mail`,
# entered the pager, sent `q` 7+ times in a row trying to escape.
_REPETITION_THRESHOLD = 3
_REPETITION_WINDOW = 5

# Pane-bloat threshold (bytes). Triggered when visible + scrollback +
# pane_log combined exceeds this size — a signal that long content
# (transcripts, log dumps, file bodies) has accumulated in the pane
# and every subsequent observation will pay for it. Real-use trigger:
# yt-soak's 49 KB transcript stayed in pane scrollback after the
# first task, blowing per-key prompt-token rate limits on every
# subsequent decision. 20 KB is generous for normal CLI activity
# (which rarely fills more than a few hundred lines of pane buffer)
# but trips on long-content workloads where the LLM should be using
# file-helpers instead.
_PANE_BLOAT_THRESHOLD_CHARS = 20_000


def _detect_pane_bloat(visible: str, scrollback: str, pane_log: str) -> str | None:
    """Surface a warning when pane state has grown large.

    Triggered when visible + scrollback + pane_log combined exceeds
    `_PANE_BLOAT_THRESHOLD_CHARS`. Returns a human-readable string
    naming the size and prescribing the file-helper pattern; returns
    None below threshold (most observations).

    Why: the persistent-agent pane retains state across tasks. Long
    content (transcripts, log dumps, large file `cat`s) lingers in
    scrollback / pane_log and gets re-billed in every subsequent LLM
    call's observation payload. Surfacing a size signal explicitly
    nudges the LLM toward 'write to a file, brief stdout' patterns
    rather than dumping content into the pane.
    """
    total = len(visible) + len(scrollback) + len(pane_log)
    if total < _PANE_BLOAT_THRESHOLD_CHARS:
        return None
    return (
        f"PANE BLOAT WARNING: visible + scrollback + pane_log totals "
        f"{total:,} bytes (~{total // 4:,} tokens). Every subsequent "
        f"observation pays for this. Stop `cat`-ing large files into "
        f"the pane. Use `head -N`, `tail -N`, `wc -l`, or write the "
        f"content to a file (e.g. `cmd > /tmp/<file>`) and only print "
        f"a brief status (file path, line count, 'OK') back to the "
        f"pane. If a previous command dumped a long output, run "
        f"`clear` to reset visible buffer (note: scrollback / pane_log "
        f"still retain it, but new observations stop showing it)."
    )


def _detect_repetition(action_history: list[ActionRecord]) -> str | None:
    """Surface a warning when the LLM is mashing the same tool call.

    Returns a human-readable string if the same (tool, args) appeared
    >=_REPETITION_THRESHOLD times in the last _REPETITION_WINDOW
    actions. Returns None otherwise (most of the time).

    The signal already exists implicitly in `action_history`, but
    smaller models miss it. Surfacing a derived field that names the
    pattern explicitly nudges the LLM to break out of the loop —
    'try a fundamentally different approach (done() to bail, send_signal,
    or a different command)'."""
    if len(action_history) < _REPETITION_THRESHOLD:
        return None
    recent = action_history[-_REPETITION_WINDOW:]
    counts: dict[tuple[str, str], int] = {}
    for a in recent:
        # Hash by tool + JSON-serialised args. sort_keys for stable
        # comparison across dict insertion-order quirks.
        key = (a.tool, json.dumps(a.args, sort_keys=True))
        counts[key] = counts.get(key, 0) + 1
    (top_tool, top_args), top_count = max(counts.items(), key=lambda kv: kv[1])
    if top_count < _REPETITION_THRESHOLD:
        return None
    return (
        f"REPETITION WARNING: tool call `{top_tool}({top_args})` has fired "
        f"{top_count} times in your last {len(recent)} actions with no "
        f"apparent progress. The pane is not responding to this approach. "
        f"Try a fundamentally different action: call `done()` to bail with "
        f"a failure summary, send a signal (SIGINT/SIGTERM) if a process is "
        f"stuck, or try a different command path entirely. Repeating the "
        f"same call again will not help."
    )


async def build_rich_payload(
    *,
    tmux: TmuxClient,
    pane: str,
    state: AgentState,
    action_history: list[ActionRecord],
    goal: str,
    scrollback_lines: int = DEFAULT_SCROLLBACK_LINES,
    max_rolling_summary_chars: int = DEFAULT_MAX_ROLLING_SUMMARY_CHARS,
    max_scrollback_chars: int = DEFAULT_MAX_SCROLLBACK_CHARS,
    max_pane_log_chars: int = DEFAULT_MAX_PANE_LOG_CHARS,
    compress_snapshots: bool = True,
) -> dict[str, Any]:
    """Materialise the 3-layer Rich observation payload for the reasoner.

    The pane IS the session history: scrollback depth (``scrollback_lines``)
    and char cap (``max_scrollback_chars``) default to values that cover a
    typical noisy CLI session — 2000 lines / 64K chars. Raise them for busier
    agents; lower them only if the model context is constrained.

    Text fields are tail-truncated to keep payload size bounded; the tail
    (most-recent content) is retained.

    Alt-screen TUIs (``less``, ``vim``, ``htop``) overwrite the visible pane
    and their content is NOT in tmux scrollback after exit. The payload
    therefore includes a ``pane_log`` field populated from a ``pipe-pane``
    retention log maintained by :class:`TmuxClient`, so TUI output is
    recoverable by the reasoner.
    """
    if scrollback_lines < 0:
        raise ValueError(f"scrollback_lines must be >= 0, got {scrollback_lines}")

    # Snapshot mutable state BEFORE any await so concurrent pushes don't
    # land in this payload's recent_events / epoch.
    epoch = state.epoch
    events_snapshot = state.recent_events()
    rolling = state.rolling_summary

    # Run the three tmux calls concurrently (~3x faster than sequential).
    visible, scrollback, cmd = await asyncio.gather(
        tmux.capture_pane(pane, ansi=True),
        tmux.capture_pane(pane, scrollback=scrollback_lines),
        tmux.current_command(pane),
    )

    # Read the pane retention log (pipe-pane sink). This is the authoritative
    # "pane is history" fallback — captures alt-screen TUI output that tmux's
    # own scrollback loses on TUI exit.
    pane_log = _read_pane_log_tail(tmux, pane, max_pane_log_chars)

    scrollback_field = scrollback[-max_scrollback_chars:]
    if compress_snapshots:
        scrollback_field = compress_scrollback_against_pane_log(scrollback_field, pane_log)

    payload = {
        "goal": goal,
        "rolling_summary": rolling[-max_rolling_summary_chars:],
        "recent_events": [
            {"ts": e.ts, "tier": e.tier.value, "kind": e.kind.value, "payload": e.payload}
            for e in events_snapshot
        ],
        "current_observation": {
            "epoch": epoch,
            "visible": visible,
            "scrollback": scrollback_field,
            "pane_log": pane_log,
            "current_command": cmd,
        },
        "action_history": [
            {"ts": a.ts, "epoch": a.epoch, "tool": a.tool, "args": a.args}
            for a in action_history[-5:]
        ],
    }
    repetition = _detect_repetition(action_history)
    if repetition is not None:
        payload["repetition_warning"] = repetition

    bloat = _detect_pane_bloat(visible, scrollback_field, pane_log)
    if bloat is not None:
        payload["pane_bloat_warning"] = bloat

    # Bucket-as-content-carrier (`docs/plans/2026-04-28-bucket-as-content-carrier.md`):
    # consume the most recent BucketRelease and ride it alongside the snapshot.
    # One-shot — `consume_release` clears `state.last_release` so successive
    # payloads after one tip don't re-emit the same trajectory. Field is
    # omitted when there's nothing to ride (very first cycle, or already
    # consumed). The reasoner reads `bucket_release.drips` top-to-bottom as
    # the timeline of what happened since the last wake.
    release = state.consume_release()
    if release is not None:
        payload["bucket_release"] = release.to_dict()

    # Guard the LiteLLM boundary: the payload must be JSON-serialisable.
    try:
        json.dumps(payload)
    except TypeError as e:
        raise PayloadValidationError(f"payload contains non-JSON-safe value: {e}") from e

    return payload
