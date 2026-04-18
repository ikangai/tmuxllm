from __future__ import annotations

import asyncio
import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path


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
    # Directory where per-pane retention logs live. Plain attribute so callers
    # (tests, agent setup) can override. Log files persist for the lifetime of
    # the tmux server; cleanup is the caller's responsibility.
    log_dir: Path = field(default_factory=lambda: Path("/tmp"))
    _logged_panes: set[str] = field(default_factory=set, init=False, repr=False)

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
        await self.ensure_pane_log(pane)
        args = ["capture-pane", "-p", "-t", pane]
        if ansi:
            args.append("-e")
        if scrollback:
            args += ["-S", f"-{scrollback}"]
        return await self._run(*args)

    def pane_log_path(self, pane: str) -> Path:
        sock = self.socket or "default"
        # tmux interprets `%` in pipe-pane shell-command as a format-string prefix
        # and would consume pane ids like "%0"; swap them out of the path.
        safe_pane = pane.replace("/", "_").replace("%", "pct")
        return self.log_dir / f"tmuxllm-panelog-{sock}-{safe_pane}.log"

    async def ensure_pane_log(self, pane: str) -> Path:
        """Idempotently enable pipe-pane retention for `pane`. Returns the log path.

        Alt-screen TUIs (less, vim, htop) overwrite the visible screen and their
        content is not in tmux scrollback after exit. Routing every byte through
        `pipe-pane` to a persistent log gives the reasoner a faithful history.

        The log contains every byte the pane emits, including LLM-observed
        secrets if they happen to be echoed. Pre-create with mode 0o600 so
        the file isn't world-readable under a typical 0022 umask. For
        multi-user hosts, also set `log_dir` to a private directory
        (README §Security).
        """
        path = self.pane_log_path(pane)
        if pane in self._logged_panes:
            return path
        self.log_dir.mkdir(parents=True, exist_ok=True)
        # Pre-create restricted so pane output isn't world-readable on hosts
        # with a permissive umask. touch(mode=...) only applies to creation;
        # os.chmod fixes existing files from a prior run too.
        path.touch(mode=0o600, exist_ok=True)
        os.chmod(path, 0o600)
        await self._run("pipe-pane", "-t", pane, f"cat >> {path}")
        self._logged_panes.add(pane)
        return path

    async def current_command(self, pane: str) -> str:
        return (
            await self._run("display-message", "-p", "-t", pane, "#{pane_current_command}")
        ).strip()

    async def pane_pid(self, pane: str) -> int:
        return int((await self._run("display-message", "-p", "-t", pane, "#{pane_pid}")).strip())

    async def pane_tty(self, pane: str) -> str:
        return (await self._run("display-message", "-p", "-t", pane, "#{pane_tty}")).strip()

    async def send_keys(self, pane: str, text: str) -> None:
        await self.ensure_pane_log(pane)
        await self._run("send-keys", "-l", "-t", pane, text)

    async def send_enter(self, pane: str) -> None:
        await self.ensure_pane_log(pane)
        await self._run("send-keys", "-t", pane, "Enter")

    async def send_named_key(self, pane: str, key: str) -> None:
        await self.ensure_pane_log(pane)
        await self._run("send-keys", "-t", pane, key)

    async def set_hook(self, pane: str, hook: str, command: str) -> None:
        await self._run("set-hook", "-t", pane, hook, command)

    async def set_option(self, pane: str, option: str, value: str) -> None:
        await self._run("set-option", "-t", pane, option, value)

    async def pipe_pane(self, pane: str, shell_cmd: str) -> None:
        await self._run("pipe-pane", "-o", "-t", pane, shell_cmd)
