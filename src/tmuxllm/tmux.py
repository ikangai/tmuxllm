from __future__ import annotations

import asyncio
from dataclasses import dataclass


@dataclass
class TmuxClient:
    socket: str | None = None  # None → default tmux socket

    def _argv(self, *args: str) -> list[str]:
        base = ["tmux"]
        if self.socket:
            base += ["-L", self.socket]
        return base + list(args)

    async def _run(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._argv(*args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"tmux {args!r} failed: {err.decode()}")
        return out.decode()

    async def capture_pane(self, pane: str, *, scrollback: int = 0, ansi: bool = False) -> str:
        args = ["capture-pane", "-p", "-t", pane]
        if ansi:
            args.append("-e")
        if scrollback:
            args += ["-S", f"-{scrollback}"]
        return await self._run(*args)

    async def current_command(self, pane: str) -> str:
        return (
            await self._run("display-message", "-p", "-t", pane, "#{pane_current_command}")
        ).strip()

    async def pane_pid(self, pane: str) -> int:
        return int((await self._run("display-message", "-p", "-t", pane, "#{pane_pid}")).strip())

    async def pane_tty(self, pane: str) -> str:
        return (await self._run("display-message", "-p", "-t", pane, "#{pane_tty}")).strip()
