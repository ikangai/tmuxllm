from __future__ import annotations

import asyncio
import os
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from .classifier import Pattern, PatternMatcher
from .events import Event, Kind, Tier
from .tmux import TmuxClient, TmuxError

_KIND_MAP = {
    "activity": Kind.ACTIVITY,
    "silence": Kind.SILENCE,
    "bell": Kind.BELL,
}


class ActivityRateTracker:
    """Per-pane sliding-window counter of ACTIVITY arrivals.

    Design doc §5 marks `alert-activity > 10 Hz` as NOISE (dropped before the
    bucket). That rule is enforced by the Classifier, which reads
    `payload['rate_hz']`; this tracker computes that number. Window is
    configurable; default 1.0s matches the Hz unit the rule is written in.
    """

    def __init__(self, window_s: float = 1.0):
        self._window_s = window_s
        self._timestamps: dict[str, deque[float]] = defaultdict(deque)

    def record(self, pane: str, now_mono: float) -> None:
        self._timestamps[pane].append(now_mono)

    def rate_hz(self, pane: str, now_mono: float) -> int:
        ts = self._timestamps.get(pane)
        if not ts:
            return 0
        cutoff = now_mono - self._window_s
        while ts and ts[0] < cutoff:
            ts.popleft()
        return len(ts)


class HookListener:
    def __init__(self, socket_path: str, on_event: Callable[[tuple[Kind, str]], None]):
        self.socket_path = socket_path
        self._on_event = on_event
        self.ready = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._server: asyncio.Server | None = None

    async def run(self) -> None:
        try:
            try:
                if os.path.exists(self.socket_path):  # noqa: ASYNC240
                    os.unlink(self.socket_path)
                os.makedirs(Path(self.socket_path).parent, exist_ok=True)  # noqa: ASYNC240
                # Narrow the umask across the bind so the kernel creates the
                # socket 0o600 atomically. Closes the bind→chmod microwindow
                # where another local user could connect(2) under a permissive
                # mode and forge hook events. The restore in `finally` keeps
                # any concurrent filesystem work in this process on its
                # original umask (listener startup happens once, before the
                # reasoner does any filesystem work — narrow window).
                prev_umask = os.umask(0o077)
                try:
                    # backlog=256 (default is 100): defensive headroom for hook bursts;
                    # tmux rarely fires >10 Hz but rapid startup can queue several at once.
                    self._server = await asyncio.start_unix_server(
                        self._handle, path=self.socket_path, backlog=256
                    )
                finally:
                    os.umask(prev_umask)
                # Belt-and-braces: still chmod after bind in case an unusual
                # platform ignores the umask for AF_UNIX sockets.
                os.chmod(self.socket_path, 0o600)
            finally:
                # Always unblock callers of ready.wait(); they can then
                # await the task to observe any startup error.
                self.ready.set()
            await self._stop_event.wait()
        finally:
            # Always close the bound server, even if setup raised after bind.
            if self._server is not None:
                self._server.close()
                await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async for line in reader:
                parts = line.decode().strip().split(maxsplit=1)
                if len(parts) != 2:
                    continue
                kind_str, pane = parts
                kind = _KIND_MAP.get(kind_str)
                if kind is not None:
                    self._on_event((kind, pane))
        finally:
            writer.close()
            await writer.wait_closed()

    def stop(self) -> None:
        self._stop_event.set()


@dataclass
class _Snapshot:
    cmd: str = ""
    tpgid: int = -1
    # None = "not yet sampled"; distinguishes the initial tick from a real
    # False→True transition so we don't emit a spurious ALT_SCREEN_CHANGE on
    # first read (mirrors the `cmd` empty-string guard).
    alternate_on: bool | None = None


@dataclass
class Poller:
    tmux: TmuxClient
    pane: str
    shell_pid: int
    on_event: Callable[[Event], None]
    interval_s: float = 0.1
    _stop: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _snap: _Snapshot = field(init=False, default_factory=_Snapshot)

    async def _read_tpgid(self, tty: str) -> int:
        # ps -o tpgid= -t <tty>; strip leading /dev/.
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-o",
            "tpgid=",
            "-t",
            tty.removeprefix("/dev/"),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        for line in out.decode().splitlines():
            try:
                return int(line.strip())
            except ValueError:
                continue
        return -1

    def _emit_pane_dead(self) -> None:
        """Emit a one-shot PANE_DEAD event. Called on first tmux failure and
        the caller returns immediately afterwards — no repeat emissions."""
        self.on_event(
            Event(
                ts=time.time(),
                tier=Tier.HIGH,
                kind=Kind.PANE_DEAD,
                payload={"pane": self.pane},
            )
        )

    async def run(self) -> None:
        try:
            tty = await self.tmux.pane_tty(self.pane)
        except TmuxError:
            # Pane was already gone when we started (stale pane_id, tmux
            # server crashed between agent setup and poll start). Surface
            # PANE_DEAD so the reasoner can terminate cleanly instead of
            # letting the TmuxError bubble up through the TaskGroup.
            self._emit_pane_dead()
            return
        while not self._stop.is_set():
            now = time.time()
            try:
                flags = await self.tmux.pane_flags(self.pane)
            except TmuxError:
                # Any tmux query for a dead pane fails. Emit PANE_DEAD once
                # and exit; the reasoner will synthesize a `done` decision.
                self._emit_pane_dead()
                return
            cmd = flags.current_command
            alt = flags.alternate_on
            tpgid = await self._read_tpgid(tty)
            if cmd != self._snap.cmd and self._snap.cmd:
                self.on_event(
                    Event(
                        ts=now,
                        tier=Tier.HIGH,
                        kind=Kind.CMD_CHANGE,
                        payload={"from": self._snap.cmd, "to": cmd},
                    )
                )
            # Treat -1 as "read failed"; don't emit or update snapshot.
            if tpgid != -1 and tpgid != self._snap.tpgid and self._snap.tpgid != -1:
                kind = Kind.PROMPT_READY if tpgid == self.shell_pid else Kind.TOOL_STARTED
                self.on_event(Event(ts=now, tier=Tier.HIGH, kind=kind, payload={"tpgid": tpgid}))
            # Alt-screen transition: only emit after we have a prior sample
            # (first read == None). A flicker (smcup→rmcup inside one tick)
            # is silently absorbed — bucket.drain() on the next HIGH event
            # handles the pathological case.
            if self._snap.alternate_on is not None and alt != self._snap.alternate_on:
                self.on_event(
                    Event(
                        ts=now,
                        tier=Tier.HIGH,
                        kind=Kind.ALT_SCREEN_CHANGE,
                        payload={"alternate_on": alt},
                    )
                )
            self._snap = _Snapshot(
                cmd=cmd,
                tpgid=tpgid if tpgid != -1 else self._snap.tpgid,
                alternate_on=alt,
            )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
            except TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()


@dataclass
class RegexScanner:
    patterns: tuple[Pattern, ...]
    capture: Callable[[], Awaitable[str]]
    on_event: Callable[[Event], None]
    min_interval_s: float = 0.1
    _last_scan_ts: float = field(init=False, default=0.0)
    _matcher: PatternMatcher = field(init=False)
    # Last scan's hit fingerprints (pattern name → sample text) so we
    # can emit only on edge transitions: a hit that wasn't in the
    # previous scan, OR a hit whose sample text changed (e.g. a fresh
    # error line scrolled into view). Without this, a sticky pattern
    # like "fatal: unable to use my own hostname" left in pane scroll-
    # back fires PATTERN_MATCH on every scan (up to 10 Hz), interrupt
    # gets set every time, and wait_for_settling never completes —
    # the agent hangs forever between decisions despite the pane
    # being functionally idle.
    _prev_hits: dict[str, str] = field(init=False, default_factory=dict)
    # Hash of the previous scan's pane text. None until first capture.
    # Used to emit `CONTENT_CHANGED` when the visible pane content
    # changes between scans without matching any curated pattern. The
    # hash compresses the comparison so we don't keep a 600-line text
    # buffer alive between scans.
    _prev_text_hash: int | None = field(init=False, default=None)
    _prev_text_len: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self._matcher = PatternMatcher(self.patterns)

    async def scan_once(self) -> None:
        # Debounce on monotonic clock (immune to NTP skew);
        # Event.ts uses wall-clock for human/LLM-readable timestamps.
        mono = time.monotonic()
        if mono - self._last_scan_ts < self.min_interval_s:
            return
        self._last_scan_ts = mono
        ts = time.time()
        text = await self.capture()
        hits = self._matcher.scan(text)
        new_fingerprints: dict[str, str] = {h.name: h.sample for h in hits}
        any_pattern_emitted = False
        for h in hits:
            # Suppress an emit when the same pattern name with the same
            # sample fired in the previous scan — the pane hasn't
            # changed in a way the LLM hasn't already seen.
            if self._prev_hits.get(h.name) == h.sample:
                continue
            any_pattern_emitted = True
            self.on_event(
                Event(
                    ts=ts,
                    tier=Tier.HIGH,
                    kind=Kind.PATTERN_MATCH,
                    payload={
                        "name": h.name,
                        "count": h.count,
                        "sample": h.sample,
                        # Carry the pattern's priority bit so AgentState.push
                        # can set the priority flag for settling-gate bypass.
                        "priority": h.priority,
                    },
                )
            )
        self._prev_hits = new_fingerprints

        # Content-hash diff. Emit CONTENT_CHANGED if the pane text changed
        # since the last scan AND no PATTERN_MATCH already covered it
        # (PATTERN_MATCH already carries the relevant trajectory). Skips
        # the very first scan (baseline). `chars_delta` is the absolute
        # difference in length — a coarse proxy for how much changed,
        # the scaffolding for an eventual content-weight bucket channel.
        text_hash = hash(text)
        if (
            self._prev_text_hash is not None
            and text_hash != self._prev_text_hash
            and not any_pattern_emitted
        ):
            self.on_event(
                Event(
                    ts=ts,
                    tier=Tier.LOW,
                    kind=Kind.CONTENT_CHANGED,
                    payload={"chars_delta": abs(len(text) - self._prev_text_len)},
                )
            )
        self._prev_text_hash = text_hash
        self._prev_text_len = len(text)
