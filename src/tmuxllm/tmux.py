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

    async def send_keys(self, pane: str, text: str) -> None:
        await self._run("send-keys", "-l", "-t", pane, text)

    async def send_enter(self, pane: str) -> None:
        await self._run("send-keys", "-t", pane, "Enter")

    async def send_named_key(self, pane: str, key: str) -> None:
        await self._run("send-keys", "-t", pane, key)

    async def set_hook(self, pane: str, hook: str, command: str) -> None:
        await self._run("set-hook", "-t", pane, hook, command)

    async def set_option(self, pane: str, option: str, value: str) -> None:
        await self._run("set-option", "-t", pane, option, value)

    async def pipe_pane(self, pane: str, shell_cmd: str) -> None:
        await self._run("pipe-pane", "-o", "-t", pane, shell_cmd)
