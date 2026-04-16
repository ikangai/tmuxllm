from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass


class TmuxError(RuntimeError):
    """Raised when a tmux subprocess fails or times out."""

    def __init__(
        self,
        args: tuple[str, ...],
        *,
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        timeout_s: float | None = None,
    ) -> None:
        self.args = args
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.timeout_s = timeout_s
        if timeout_s is not None:
            msg = f"tmux {args!r} timed out after {timeout_s}s"
        else:
            msg = f"tmux {args!r} failed (exit {exit_code}): {stderr.strip()!r}"
        super().__init__(msg)


@dataclass
class TmuxClient:
    socket: str | None = None  # None → default tmux socket
    default_timeout_s: float = 10.0

    def _argv(self, *args: str) -> list[str]:
        base = ["tmux"]
        if self.socket:
            base += ["-L", self.socket]
        return base + list(args)

    async def _run(self, *args: str, timeout: float | None = None) -> str:  # noqa: ASYNC109
        timeout_s = self.default_timeout_s if timeout is None else timeout
        proc = await asyncio.create_subprocess_exec(
            *self._argv(*args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(timeout_s):
                out, err = await proc.communicate()
        except TimeoutError:
            proc.kill()
            with contextlib.suppress(ProcessLookupError):
                await proc.wait()
            raise TmuxError(args, timeout_s=timeout_s) from None
        if proc.returncode != 0:
            raise TmuxError(
                args,
                exit_code=proc.returncode,
                stdout=out.decode(),
                stderr=err.decode(),
            )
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
