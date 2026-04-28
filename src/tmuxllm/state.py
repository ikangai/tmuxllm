from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .bucket import BucketRelease, Drip
from .events import Event, Kind, Tier
from .llm import UsageStats

# Per-kind bucket weights. Phase 0 has one LOW-tier kind (ACTIVITY); future
# LOW kinds (e.g. pattern_match_soft) can be added here without touching the
# call site. Kinds missing from this table fall back to 1.0 in push().
_WEIGHTS: dict[Kind, float] = {
    Kind.ACTIVITY: 1.0,
}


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
      - level held non-zero for `max_wait_s` → cause="max_wait"
      - `force_release` called externally → cause="priority"

    Level decays at `leak_rate` units/second, so sustained low-rate drips
    below the leak don't tip. When level decays back to zero, the drip
    list also clears — drips from a long-past accumulation period don't
    pile up forever.
    """

    capacity: float = 10.0
    leak_rate: float = 1.0
    max_wait_s: float = 30.0
    _level: float = 0.0
    _drips: list[Drip] = field(default_factory=list)
    _first_nonempty_mono: float | None = None
    _last_leak_mono: float | None = None

    def drip(self, drip: Drip, now_mono: float) -> BucketRelease | None:
        """Add a Drip; return BucketRelease iff this drip tipped the bucket."""
        self._leak_to(now_mono)
        was_empty = self._level <= 0.0
        self._level += drip.score
        self._drips.append(drip)
        if was_empty and self._level > 0.0:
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
            self._level > 0.0
            and self._first_nonempty_mono is not None
            and (now_mono - self._first_nonempty_mono) >= self.max_wait_s
        ):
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
            if self._level <= 0.0:
                # Drips from a fully-leaked accumulation period are no
                # longer relevant — the next drip starts a fresh period.
                self._first_nonempty_mono = None
                self._drips.clear()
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
    # Optional observer invoked for every non-NOISE event after it lands in
    # the log. Used by the replay session logger (design §8 known risk #7).
    # Errors from the callback are swallowed — telemetry must never crash
    # the primary observation loop.
    on_push: Callable[[Event], None] | None = None
    # Running token-spend total across the session. Accumulated by
    # `add_usage` on every decision whose Reasoner reported usage.
    # Initial zero-field instance (not None) so callers sum unconditionally.
    total_usage: UsageStats = field(default_factory=UsageStats)

    def push(self, ev: Event) -> None:
        if ev.tier is Tier.NOISE:
            return
        now_mono = time.monotonic()
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append((now_mono, ev))
        if self.on_push is not None:
            with contextlib.suppress(Exception):
                self.on_push(ev)
        if ev.tier is Tier.HIGH:
            # Priority signal rides HIGH only — it bypasses settling, which is
            # meaningless without an epoch bump (the reasoner would fetch a
            # payload built on unchanged state and get STALE from the
            # Dispatcher). Tethering to the HIGH branch enforces the invariant.
            if ev.payload.get("priority"):
                self.priority.set()
            if ev.kind is Kind.PANE_DEAD:
                self.pane_dead = True
            self._tip(now_mono)
            return
        weight = _WEIGHTS.get(ev.kind, 1.0)
        # Construct a Drip for the bucket — Task 4 will replace the
        # _WEIGHTS lookup with score_change(ev). For now, the wrapping
        # keeps bucket-internal state consistent with the new API.
        drip = Drip(ts=ev.ts, score=weight, kind=ev.kind.value, payload=dict(ev.payload))
        if self.bucket.drip(drip, now_mono) is not None:
            self._tip(now_mono)

    def tick(self, now_mono: float | None = None) -> bool:
        """Advance the bucket watchdog from the pipeline scan loop.

        Returns True if the bucket tipped on this tick (rare but possible when
        the max-wait watchdog fires without a new drip).
        """
        mono = time.monotonic() if now_mono is None else now_mono
        if self.bucket.poll(mono) is not None:
            self._tip(mono)
            return True
        return False

    def _tip(self, now_mono: float) -> None:
        # A HIGH-tier path may have bypassed bucket.drip but pending LOW weight
        # could still be sitting in the bucket. Drain it so a later watchdog
        # doesn't produce a redundant second wake for the same reasoning cycle.
        self.bucket._drain(now_mono)
        self.epoch += 1
        self.interrupt.set()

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
