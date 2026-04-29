from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .classifier import DEFAULT_PATTERNS, classify_tier
from .events import Event, Kind, Tier
from .sensor import ActivityRateTracker, HookListener, Poller, RegexScanner
from .state import AgentState
from .tmux import TmuxClient, TmuxError


@dataclass
class PipelineRunner:
    tmux: TmuxClient
    pane: str
    state: AgentState
    socket_path: str
    # Bound on bucket silence. Even with a perfectly idle pane (no output,
    # no commands) the scan loop emits one HEARTBEAT every `heartbeat_s`,
    # so the bucket gets at least one drip and the max_wait watchdog can
    # tip. Defensive backstop against the bug class found in the wake-gate
    # Task 4 stall (`docs/plans/2026-04-29-sensor-stall-investigation.md`).
    # Default is generous (60s) — the heartbeat is a "nothing's happened"
    # marker, not a primary drip source. Keep it well above max_wait_s
    # so it doesn't dominate the trajectory in normal operation.
    heartbeat_s: float = 180.0
    ready: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _stop: asyncio.Event = field(init=False, default_factory=asyncio.Event)
    _rate_tracker: ActivityRateTracker = field(init=False, default_factory=ActivityRateTracker)

    def _ingest_hook(self, msg: tuple[Kind, str]) -> None:
        kind, pane = msg
        payload: dict = {}
        if kind is Kind.ACTIVITY:
            now_mono = time.monotonic()
            self._rate_tracker.record(pane, now_mono)
            payload["rate_hz"] = self._rate_tracker.rate_hz(pane, now_mono)
        tier = classify_tier(kind, payload)
        self.state.push(Event(ts=time.time(), tier=tier, kind=kind, payload=payload))

    def _ingest_event(self, ev: Event) -> None:
        # Sensor-emitted events carry their tier already; push as-is.
        self.state.push(ev)

    async def run(self) -> None:
        shell_pid = await self.tmux.pane_pid(self.pane)
        listener = HookListener(self.socket_path, on_event=self._ingest_hook)
        poller = Poller(
            tmux=self.tmux,
            pane=self.pane,
            shell_pid=shell_pid,
            on_event=self._ingest_event,
        )
        scanner = RegexScanner(
            DEFAULT_PATTERNS,
            capture=lambda: self.tmux.capture_pane(self.pane, scrollback=100),
            on_event=self._ingest_event,
        )

        last_heartbeat = time.monotonic()

        async def scan_loop() -> None:
            nonlocal last_heartbeat
            while not self._stop.is_set():
                try:
                    await scanner.scan_once()
                except TmuxError:
                    # Pane is dead (or tmux is transiently unhappy). Poller
                    # is the single source of PANE_DEAD truth — we MUST NOT
                    # emit a duplicate here. Swallow silently; a transient
                    # error resolves on the next 100ms tick, and a real
                    # pane death is already routed through the Poller path.
                    # Without this suppression, TmuxError propagates through
                    # the TaskGroup and tears everything down before the
                    # reasoner gets to synthesise its `done` (§8 risk #5).
                    pass
                now_mono = time.monotonic()
                # Heartbeat watchdog: ensure at least one drip per
                # heartbeat_s reaches the bucket so max_wait can fire on a
                # fully idle pane. Without this, a single missed event
                # leaves the reasoner blocked indefinitely (cf. wake-gate
                # Task 4 stall).
                if now_mono - last_heartbeat >= self.heartbeat_s:
                    self._ingest_event(
                        Event(
                            ts=time.time(),
                            tier=Tier.LOW,
                            kind=Kind.HEARTBEAT,
                            payload={},
                        )
                    )
                    last_heartbeat = now_mono
                self.state.tick(now_mono)  # bucket max-wait watchdog
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=0.1)
                except TimeoutError:
                    pass

        async with asyncio.TaskGroup() as tg:
            tg.create_task(listener.run())
            tg.create_task(poller.run())
            tg.create_task(scan_loop())
            # Listener is the one that must bind the socket; wait for it.
            await listener.ready.wait()
            self.ready.set()
            try:
                await self._stop.wait()
            finally:
                listener.stop()
                poller.stop()

    def stop(self) -> None:
        self._stop.set()
