from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

from .events import Kind

_KIND_MAP = {
    "activity": Kind.ACTIVITY,
    "silence": Kind.SILENCE,
    "bell": Kind.BELL,
}


class HookListener:
    def __init__(self, socket_path: str, on_event: Callable[[tuple[Kind, str]], None]):
        self.socket_path = socket_path
        self._on_event = on_event
        self.ready = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._server: asyncio.base_events.Server | None = None

    async def run(self) -> None:
        try:
            if os.path.exists(self.socket_path):  # noqa: ASYNC240
                os.unlink(self.socket_path)
            os.makedirs(Path(self.socket_path).parent, exist_ok=True)  # noqa: ASYNC240
            self._server = await asyncio.start_unix_server(self._handle, path=self.socket_path)
            os.chmod(self.socket_path, 0o600)
        finally:
            # Always unblock callers of ready.wait(); they can then
            # await the task to observe any startup error.
            self.ready.set()
        try:
            await self._stop_event.wait()
        finally:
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
