from __future__ import annotations

import asyncio
import contextlib
import importlib.resources
import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path


def _pane_output_trigger_path() -> str:
    """Resolve the bundled pane-output-trigger script path.

    Lazy import-style helper (rather than module-level constant) so test
    code can monkeypatch at the call site without importing this module's
    private constant. Same pattern as `installer._agent_trigger_path`.
    """
    ref = importlib.resources.files("tmuxllm").joinpath("scripts/pane-output-trigger")
    return str(ref)


@dataclass(frozen=True)
class PaneFlags:
    """Snapshot of pane-state fields the Sensor polls together.

    Returned by TmuxClient.pane_flags. Extend (rather than adding parallel
    methods) when new tmux format strings need to ride the same RPC.
    """

    current_command: str
    alternate_on: bool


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

    async def ensure_pane_log(self, pane: str, *, socket_path: str | None = None) -> Path:
        """Idempotently enable pipe-pane retention for `pane`. Returns the log path.

        Alt-screen TUIs (less, vim, htop) overwrite the visible screen and their
        content is not in tmux scrollback after exit. Routing every byte through
        `pipe-pane` to a persistent log gives the reasoner a faithful history.

        When `socket_path` is provided, the pipe-pane command is the bundled
        `pane-output-trigger` script which writes every byte to the log AND
        emits debounced `activity <pane>` lines to that socket. tmux only
        allows one `pipe-pane` per pane, so retention and activity-trigger
        are combined into one process. See
        `docs/plans/2026-04-29-sensor-stall-investigation.md` for why this
        replaces the old alert-activity hook path.

        Idempotent per-instance: if the same TmuxClient already piped this
        pane, this is a no-op. Combine that with `install_pane_hooks`
        running first (in `agent.run_agent`) so the activity trigger is
        installed before `_normalise_pane_shell`'s `send_keys` call hits
        this method without a socket_path and would otherwise install the
        plain log-only pipe.

        The log contains every byte the pane emits, including LLM-observed
        secrets if they happen to be echoed. Creation uses O_CREAT|O_EXCL|
        O_NOFOLLOW with mode 0o600 so pane output is private under any
        umask and a pre-planted symlink (classic /tmp race) cannot redirect
        the log into an attacker-chosen file. Existing files from a prior
        run are tightened via fchmod on the opened fd (also NOFOLLOW) so
        the same symlink vector is closed on the reuse path. For multi-user
        hosts, also set `log_dir` to a private directory (README §Security).

        Raises `PermissionError` if the log path lives in a directory this
        process can't chmod into (e.g. NFS with squashed ownership) — failing
        loud is preferred to silently leaving a world-readable log.
        """
        path = self.pane_log_path(pane)
        if pane in self._logged_panes:
            return path
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._secure_create_pane_log(path)
        # Shell-quote everything: tmux pipe-pane evaluates the command via
        # /bin/sh, so paths with spaces or shell metacharacters would
        # otherwise truncate the redirection target or break argv.
        if socket_path is None:
            cmd = f"cat >> {shlex.quote(str(path))}"
        else:
            trigger = _pane_output_trigger_path()
            cmd = (
                f"TMUXLLM_SOCKET={shlex.quote(socket_path)} "
                f"{shlex.quote(trigger)} "
                f"{shlex.quote(str(path))} {shlex.quote(pane)}"
            )
        await self._run("pipe-pane", "-t", pane, cmd)
        self._logged_panes.add(pane)
        return path

    @staticmethod
    def _secure_create_pane_log(path: Path) -> None:
        """Create or open-and-tighten the pane log with symlink protection.

        O_EXCL guarantees fresh creation — if the file exists (prior run) we
        fall through to a NOFOLLOW re-open + fchmod. fchmod on the open fd
        avoids an os.chmod path-reresolution race.
        """
        try:
            fd = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
        except FileExistsError:
            # Existing file from a prior run. Open without creating and
            # without following symlinks; fchmod tightens mode if umask
            # left it loose. ELOOP from NOFOLLOW propagates intentionally
            # — a symlink at this path is almost certainly an attack.
            fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)

    async def current_command(self, pane: str) -> str:
        return (
            await self._run("display-message", "-p", "-t", pane, "#{pane_current_command}")
        ).strip()

    async def pane_flags(self, pane: str) -> PaneFlags:
        """Read multiple pane-state fields in a single display-message call.

        Batches `pane_current_command` and `alternate_on` — both polled by the
        Sensor on its 100ms tick — into one tmux RPC to halve subprocess cost
        on the hot path. `|` separator is safe: tmux command names and the
        binary `alternate_on` flag do not contain it.
        """
        raw = (
            await self._run(
                "display-message",
                "-p",
                "-t",
                pane,
                "#{pane_current_command}|#{alternate_on}",
            )
        ).strip()
        # rsplit on the stable terminator: `alternate_on` is guaranteed "0" or
        # "1" by tmux, so anchoring from the right stays correct even if a
        # future tmux version lets command names contain `|` (they currently
        # cannot, but this is a cheap defensive choice).
        cmd, alt = raw.rsplit("|", 1)
        return PaneFlags(current_command=cmd, alternate_on=alt == "1")

    async def pane_pid(self, pane: str) -> int:
        return int((await self._run("display-message", "-p", "-t", pane, "#{pane_pid}")).strip())

    async def pane_tty(self, pane: str) -> str:
        return (await self._run("display-message", "-p", "-t", pane, "#{pane_tty}")).strip()

    async def send_keys(self, pane: str, text: str) -> None:
        """Type `text` literally into the pane.

        Multi-line text is delivered line-by-line with Enter between
        lines. There's a substrate bug — reproduced deterministically
        in tests/test_tmux.py — where `tmux send-keys -l` with a long
        multi-line argument duplicates chunks of the body in the pty
        write loop. The yt-soak's corrupted summary.md and the
        spawn-archetype's corrupted persona.md both came from this:
        the LLM types a heredoc body via send-keys, the body arrives
        with mid-document fragments repeated 7-9 times, the file on
        disk reflects what bash received.

        Splitting on newlines at our layer bypasses tmux's buggy
        multi-line path entirely. Each line goes through send-keys -l
        as its own argv (with `--` so leading-dash content doesn't
        parse as a flag), separated by an Enter keypress.

        For single-line text this is a single tmux call — no behaviour
        change for the common case.
        """
        await self.ensure_pane_log(pane)
        if "\n" not in text:
            # Use `--` so text starting with `-` doesn't parse as a flag.
            await self._run("send-keys", "-l", "-t", pane, "--", text)
            return
        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                await self._run("send-keys", "-l", "-t", pane, "--", line)
            if i < len(lines) - 1:
                # Enter between lines — bash sees each line of a heredoc
                # body arrive as it would from a real keyboard.
                await self._run("send-keys", "-t", pane, "Enter")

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
