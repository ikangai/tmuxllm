from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .bucket import BucketRelease, Drip, score_change
from .events import Event, Kind, Tier
from .llm import UsageStats


@dataclass
class ShishiOdoshiBucket:
    """Leaky bucket with a max-wait watchdog; see design doc §5 decision 11
    and `docs/plans/2026-04-28-bucket-as-content-carrier.md` (revision 2).

    Accepts Drips (each carrying a score, kind, payload). The bucket
    tracks both an aggregate `_level` (the gauge) and the list of Drips
    that produced it. On tip, all accumulated Drips ride out as a
    `BucketRelease` — that's the "carry content, not just signal" change
    that distinguishes this revision from the original bucket.

    Tipping conditions (all return a `BucketRelease`; `None` otherwise):
      - level reaches `capacity` → cause="capacity"
      - any drip lands and `max_wait_s` elapses since the first drip of
        this accumulation window → cause="max_wait"
      - `force_release` called externally → cause="priority"

    Level decays at `leak_rate` units/second so sustained low-rate drips
    below the leak don't accumulate enough to tip on capacity. The
    watchdog clock and the drip list are scoped to "since last release",
    not "since level>0" — a sub-capacity burst that fully leaks before
    `max_wait_s` still fires the watchdog with the original drips, and
    a slow trickle of below-leak-rate drips eventually fires too. Without
    this, single small commands and slow trickles produced no LLM
    wake-up at all (see `docs/plans/2026-04-29-bucket-as-wake-gate.md`
    follow-ups).
    """

    capacity: float = 10.0
    leak_rate: float = 1.0
    max_wait_s: float = 120.0
    _level: float = 0.0
    _drips: list[Drip] = field(default_factory=list)
    _first_nonempty_mono: float | None = None
    _last_leak_mono: float | None = None

    def drip(self, drip: Drip, now_mono: float) -> BucketRelease | None:
        """Add a Drip; return BucketRelease iff this drip tipped the bucket."""
        self._leak_to(now_mono)
        self._level += drip.score
        self._drips.append(drip)
        # First drip of a fresh accumulation window (post-drain or post-init)
        # starts the watchdog clock. Subsequent drips inherit it — even if
        # the level decayed to zero between them, this is one window from
        # the bucket's perspective until the next release.
        if self._first_nonempty_mono is None:
            self._first_nonempty_mono = now_mono
        return self._check_tip(now_mono)

    def poll(self, now_mono: float) -> BucketRelease | None:
        """Watchdog tick. Returns BucketRelease iff max_wait fired with
        non-empty contents."""
        self._leak_to(now_mono)
        return self._check_tip(now_mono)

    def force_release(self, drip: Drip, now_mono: float) -> BucketRelease:
        """Drain accumulated drips PLUS this triggering drip into one
        release with cause='priority'. Used by the priority-bypass path
        for time-sensitive events (sudo password prompt etc.).

        Returns a release unconditionally — priority always tips.
        """
        self._leak_to(now_mono)
        self._drips.append(drip)
        self._level += drip.score
        release = BucketRelease(
            cause="priority",
            drips=tuple(self._drips),
            total_weight=sum(d.score for d in self._drips),
        )
        self._drain(now_mono)
        return release

    def _check_tip(self, now_mono: float) -> BucketRelease | None:
        cause: str | None = None
        if self._level >= self.capacity:
            cause = "capacity"
        elif (
            self._first_nonempty_mono is not None
            and (now_mono - self._first_nonempty_mono) >= self.max_wait_s
        ):
            # Any drip in this window arms the watchdog. Level may have
            # decayed back to zero — we still fire so single small bursts
            # and slow trickles produce a wake-up.
            cause = "max_wait"
        if cause is None:
            return None
        release = BucketRelease(
            cause=cause,  # type: ignore[arg-type]
            drips=tuple(self._drips),
            total_weight=sum(d.score for d in self._drips),
        )
        self._drain(now_mono)
        return release

    def _drain(self, now_mono: float) -> None:
        """Reset level + drip list + watermarks. Called after every tip."""
        self._level = 0.0
        self._drips.clear()
        self._first_nonempty_mono = None
        self._last_leak_mono = now_mono

    def _leak_to(self, now_mono: float) -> None:
        if self._last_leak_mono is None:
            self._last_leak_mono = now_mono
            return
        dt = now_mono - self._last_leak_mono
        if dt > 0 and self._level > 0:
            self._level = max(0.0, self._level - self.leak_rate * dt)
        # Note: _first_nonempty_mono and _drips intentionally NOT cleared
        # when level reaches zero. The watchdog clock and the trajectory
        # are window-scoped (since last release), not level-scoped — see
        # the class docstring. _drain is the sole reset point.
        self._last_leak_mono = now_mono


@dataclass
class AgentState:
    max_events: int = 128
    rolling_summary: str = ""
    # Each entry is (monotonic_push_time, Event). push_mono is used for eviction
    # so wall-clock NTP corrections can't stall or flood the log.
    _log: deque[tuple[float, Event]] = field(default_factory=deque)
    epoch: int = 0
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)
    # Set by events that carry `payload["priority"]=True` (currently: sudo
    # Password: matches). Lets the reasoner bypass its (α) settling gate for
    # time-sensitive prompts. Consumer (wait_for_settling) clears it on use.
    priority: asyncio.Event = field(default_factory=asyncio.Event)
    # Sticky flag: once the Sensor emits PANE_DEAD, the reasoner must
    # terminate regardless of what else lands in the log afterwards. Using a
    # flag instead of scanning recent_events() for Kind.PANE_DEAD avoids the
    # log-eviction race: a burst of >max_events HIGH events after PANE_DEAD
    # would otherwise push it out of the window and leave the reasoner
    # looping forever. Never cleared — the pane cannot come back to life.
    pane_dead: bool = False
    bucket: ShishiOdoshiBucket = field(default_factory=ShishiOdoshiBucket)
    # Last BucketRelease emitted by a tip. One-shot: cleared by
    # `consume_release()` after the next reasoner cycle reads it. Without
    # this, the same trajectory would ride in successive payloads after a
    # single tip — see `docs/plans/2026-04-28-bucket-as-content-carrier.md`.
    last_release: BucketRelease | None = None
    # Optional observer invoked for every non-NOISE event after it lands in
    # the log. Used by the replay session logger (design §8 known risk #7).
    # Errors from the callback are swallowed — telemetry must never crash
    # the primary observation loop.
    on_push: Callable[[Event], None] | None = None
    # Optional observer for bucket releases — wired to SessionLogger so the
    # session JSONL captures `bucket_release` records. Same swallow-errors
    # contract as on_push.
    on_release: Callable[[BucketRelease], None] | None = None
    # Running token-spend total across the session. Accumulated by
    # `add_usage` on every decision whose Reasoner reported usage.
    # Initial zero-field instance (not None) so callers sum unconditionally.
    total_usage: UsageStats = field(default_factory=UsageStats)

    def push(self, ev: Event) -> None:
        """Route an event through the bucket.

        All non-NOISE events drip into the bucket weighted by `score_change`.
        Priority-flagged events force-release the bucket immediately
        (preserving the time-sensitive bypass for sudo / [y/N] / etc.).
        Otherwise the bucket decides when to tip — by capacity or watchdog.

        Replaces the historical structural HIGH bypass: the `Tier.HIGH`
        branch is gone. Per-Kind importance is now expressed numerically
        in `bucket._KIND_BASELINE` and accumulates rather than triggering.
        """
        if ev.tier is Tier.NOISE:
            return
        now_mono = time.monotonic()
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append((now_mono, ev))
        if self.on_push is not None:
            with contextlib.suppress(Exception):
                self.on_push(ev)

        # Sticky flags first — they must not depend on bucket-tip outcome.
        if ev.kind is Kind.PANE_DEAD:
            self.pane_dead = True
        is_priority = bool(ev.payload.get("priority")) if isinstance(ev.payload, dict) else False
        if is_priority:
            self.priority.set()

        score = score_change(ev)
        drip = Drip(
            ts=ev.ts,
            score=score,
            kind=ev.kind.value,
            payload=dict(ev.payload) if isinstance(ev.payload, dict) else {},
        )

        if is_priority or ev.kind is Kind.PANE_DEAD:
            # Priority bypass — drain accumulated drips plus this one
            # into a single release. PANE_DEAD also routes here so the
            # reasoner wakes immediately on pane death (it's a terminal
            # signal; max_wait would be unacceptable latency).
            release = self.bucket.force_release(drip, now_mono)
            self._tip(release)
            return

        release = self.bucket.drip(drip, now_mono)
        if release is not None:
            self._tip(release)

    def tick(self, now_mono: float | None = None) -> bool:
        """Advance the bucket watchdog from the pipeline scan loop.

        Returns True if the bucket tipped on this tick (rare but possible when
        the max-wait watchdog fires without a new drip).
        """
        mono = time.monotonic() if now_mono is None else now_mono
        release = self.bucket.poll(mono)
        if release is not None:
            self._tip(release)
            return True
        return False

    def _tip(self, release: BucketRelease) -> None:
        """Record the release, bump epoch, signal interrupt.

        `last_release` is the one-shot field consumed by the next payload
        builder via `consume_release()`. Successive tips overwrite each
        other's release if not consumed in between (asyncio is single-
        threaded, so there's no race; documented behaviour for the rare
        case of two tips in the same scheduling window).
        """
        self.last_release = release
        self.epoch += 1
        self.interrupt.set()
        if self.on_release is not None:
            with contextlib.suppress(Exception):
                self.on_release(release)

    def consume_release(self) -> BucketRelease | None:
        """Return the last release and clear it.

        One-shot: a release rides in exactly one payload. Subsequent
        cycles before the next tip get None — the trajectory is read,
        not re-read.
        """
        release, self.last_release = self.last_release, None
        return release

    def add_usage(self, usage: UsageStats | None) -> None:
        """Fold a per-decision usage sample into the session total.

        None is accepted and no-ops — providers that don't report usage
        surface as `Decision.usage=None` and we don't want to force every
        caller to branch.
        """
        if usage is None:
            return
        self.total_usage = self.total_usage + usage

    def recent_events(self) -> list[Event]:
        return [ev for _push_mono, ev in self._log]

    def evict_older_than(self, max_age_s: float) -> Iterable[Event]:
        """Evict events whose push-time is more than max_age_s ago (monotonic)."""
        evicted: list[Event] = []
        now_mono = time.monotonic()
        while self._log and (now_mono - self._log[0][0]) > max_age_s:
            evicted.append(self._log.popleft()[1])
        return evicted
