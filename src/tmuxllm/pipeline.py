from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .classifier import DEFAULT_PATTERNS, classify_tier
from .events import Event, Kind
from .sensor import ActivityRateTracker, HookListener, Poller, RegexScanner
from .state import AgentState
from .tmux import TmuxClient, TmuxError


@dataclass
class PipelineRunner:
    tmux: TmuxClient
    pane: str
    state: AgentState
    socket_path: str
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

        async def scan_loop() -> None:
            while not self._stop.is_set():
                try:
                    await scanner.scan_once()
                except TmuxError:
                    # Pane is dead; Poller emits PANE_DEAD and the reasoner
                    # will terminate. Skip failed scans rather than crashing
                    # the TaskGroup — we want the PANE_DEAD path to propagate
                    # cleanly (design §8 known risk #5).
                    pass
                self.state.tick(time.monotonic())  # bucket max-wait watchdog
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
