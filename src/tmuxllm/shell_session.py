"""ShellSession: Reasoner-less entry point for external LLM agents.

Positioning: the consuming agent (Claude Code, ChatGPT with MCP, Cursor, …)
IS the reasoner. This class exposes tmuxllm's sensing + settling +
pattern-matching machinery as a compact async API so external agents don't
have to reinvent "is this shell command done?" / "did a password prompt
appear?" / "what was the exit code?" themselves.

Composition: each ShellSession owns its own tmux server (dedicated socket)
and one pane. A process hosting N sessions (e.g., an MCP server serving N
clients) is therefore isolated — no cross-session pane interference.

Exit codes are captured via a sentinel-echo trailer appended to `run()`
commands (`; echo __TMUXLLM_EXIT_<tag>=$?`). This is a v1 compromise: it
assumes a POSIX-ish shell where `;` chains commands and `$?` holds the
last exit code (bash / zsh / sh / fish-3.x-with-bashism). For commands run
inside a REPL rather than a shell, pass `capture_exit_code=False`.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

from .dispatcher import TmuxPaneExecutor
from .events import Kind
from .gates import wait_for_settling
from .installer import install_pane_hooks
from .pipeline import PipelineRunner
from .state import AgentState
from .tmux import TmuxClient, TmuxError

_EXIT_RE = re.compile(r"__TMUXLLM_EXIT_([0-9a-f]+)=(\d+)")
_SHELL_NAMES = frozenset({"bash", "zsh", "fish", "sh", "dash", "ksh"})


@dataclass(frozen=True)
class RunResult:
    """Outcome of `ShellSession.run()` — what the external agent sees.

    `status` discriminator:
      - "settled"        — pane went quiet for settle_ms; trust `exit_code`.
      - "timeout"        — timeout_s elapsed before settling; exit_code is None;
                           stdout reflects output-so-far.
      - "pattern_prompt" — a HIGH-priority pattern (e.g. `Password:`) fired
                           during the wait. Exit code typically None. The
                           agent should respond via send_text + send_key.
    """

    stdout: str
    exit_code: int | None
    status: str
    pending_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class Observation:
    """Point-in-time pane snapshot — what `ShellSession.observe()` returns.

    Designed to be cheap to call repeatedly (single capture-pane + format
    query, no LLM involvement). `epoch` lets an agent detect whether state
    has changed since a prior observation without diffing scrollback.
    """

    scrollback: str
    current_command: str
    is_idle: bool
    pending_patterns: tuple[str, ...]
    epoch: int


def _spawn_tmux_pane(socket: str, cwd: str) -> str:
    """Start a detached tmux server on `socket` with one session `t`, return
    its pane id.

    Mirrors cli._spawn_session but returns the pane synchronously. Kept
    sync (subprocess, not asyncio) because this runs exactly once per
    session during create() — async would add complexity without payoff.
    """
    subprocess.run(
        [
            "tmux",
            "-L",
            socket,
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "t",
            "-c",
            cwd,
            "-x",
            "120",
            "-y",
            "30",
        ],
        check=True,
    )
    pane = (
        subprocess.check_output(
            ["tmux", "-L", socket, "display-message", "-p", "-t", "t", "#{pane_id}"],
        )
        .decode()
        .strip()
    )
    return pane


async def _kill_tmux_server(socket: str) -> None:
    """Best-effort tmux kill-server + socket unlink. Swallows errors —
    close() must be safe to call repeatedly and must not mask upstream
    exceptions with teardown noise."""
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        "-L",
        socket,
        "kill-server",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    # tmux on macOS doesn't always unlink its socket on kill-server. Unlink
    # on a worker thread so this async function doesn't block the loop —
    # the unlink itself is fast but we also avoid the ASYNC240 lint tripping.
    import os  # noqa: PLC0415 — teardown-only

    sock_path = Path(f"/tmp/tmux-{os.getuid()}/{socket}")  # noqa: S108
    await asyncio.to_thread(_unlink_best_effort, sock_path)


def _unlink_best_effort(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


@dataclass
class ShellSession:
    """One tmux pane + its observation infra, exposed as an async API.

    Use `ShellSession.create(...)` — do not instantiate directly. The
    factory awaits pipeline startup (hook listener binding a Unix socket,
    first poller tick) before returning so the caller's first `run()` / `observe()`
    doesn't race startup.
    """

    id: str
    pane: str
    tmux: TmuxClient
    state: AgentState
    pipeline: PipelineRunner
    executor: TmuxPaneExecutor
    _tmux_server_socket: str
    _pipeline_task: asyncio.Task[None]
    _closed: bool = False
    # The shell process name (e.g. "zsh") — used to decide is_idle in observe().
    _shell_name: str = ""

    @classmethod
    async def create(
        cls,
        *,
        cwd: str | None = None,
        agent_sock_dir: Path | str | None = None,
    ) -> ShellSession:
        """Spawn a dedicated tmux server + one pane, start the sensing pipeline.

        `agent_sock_dir`: where the Unix socket for the pane-hook bridge
        lives. Must be short enough to stay under the SUN_PATH limit (~104
        chars on macOS). Defaults to ~/.tmuxllm/. Tests override to /tmp/…
        to dodge the private-var-folders prefix.
        """
        session_id = uuid.uuid4().hex[:12]
        tmux_sock = f"tmuxllm-mcp-{session_id}"
        cwd_arg = cwd or str(Path.cwd())

        pane = _spawn_tmux_pane(tmux_sock, cwd_arg)

        tmux = TmuxClient(socket=tmux_sock)
        shell_pid = await tmux.pane_pid(pane)
        # Capture the shell's process name once — used in observe() to
        # decide is_idle. A fresh pane hasn't run anything yet so
        # pane_flags.current_command is the shell itself.
        flags = await tmux.pane_flags(pane)
        shell_name = flags.current_command

        state = AgentState()

        if agent_sock_dir is None:
            sock_dir = Path.home() / ".tmuxllm"
            sock_dir.mkdir(parents=True, exist_ok=True)
        else:
            sock_dir = Path(agent_sock_dir)
            sock_dir.mkdir(parents=True, exist_ok=True)
        agent_sock = sock_dir / f"mcp-{session_id}.sock"

        await install_pane_hooks(tmux, pane, socket_path=str(agent_sock))
        pipeline = PipelineRunner(
            tmux=tmux,
            pane=pane,
            state=state,
            socket_path=str(agent_sock),
        )
        executor = TmuxPaneExecutor(tmux=tmux, pane=pane, shell_pid=shell_pid)

        pipeline_task = asyncio.create_task(pipeline.run())
        await pipeline.ready.wait()

        return cls(
            id=session_id,
            pane=pane,
            tmux=tmux,
            state=state,
            pipeline=pipeline,
            executor=executor,
            _tmux_server_socket=tmux_sock,
            _pipeline_task=pipeline_task,
            _shell_name=shell_name,
        )

    async def run(
        self,
        command: str,
        *,
        timeout_s: float = 30.0,
        settle_ms: int = 300,
        capture_exit_code: bool = True,
    ) -> RunResult:
        """Send `command` + Enter, wait for completion, return output.

        Completion contract (in priority order):
          1. Sentinel `__TMUXLLM_EXIT_<tag>=N` appears in pane → `status=settled`,
             `exit_code=N`. This is the reliable signal when capture_exit_code
             is on — the settling gate alone is not, because a fast `echo`
             can complete inside one 100ms poll tick without firing a
             TOOL_STARTED/PROMPT_READY interrupt pair.
          2. HIGH-priority pattern (e.g. `Password:`) fires during the wait →
             `status=pattern_prompt`, `exit_code=None`.
          3. `timeout_s` elapses with neither of the above → `status=timeout`,
             `exit_code=None`, stdout=output-so-far.

        When `capture_exit_code=False` (REPL mode — the shell isn't a shell),
        fall back to the settling gate alone: no sentinel is injected, so
        completion is defined as `settle_ms` of pane quiet.
        """
        tag = uuid.uuid4().hex[:8]
        sentinel = f"__TMUXLLM_EXIT_{tag}"
        payload = f"{command}; echo {sentinel}=$?" if capture_exit_code else command

        before_scrollback = await self.tmux.capture_pane(self.pane, scrollback=0)
        before_line_count = len(before_scrollback.splitlines())
        patterns_before = self._snapshot_pattern_names()

        await self.executor.send_text(payload)
        await self.executor.send_key("Enter")

        if capture_exit_code:
            status, new_patterns = await self._wait_for_sentinel(
                sentinel=sentinel,
                timeout_s=timeout_s,
                patterns_before=patterns_before,
            )
        else:
            status, new_patterns = await self._wait_for_settle(
                timeout_s=timeout_s,
                settle_ms=settle_ms,
                patterns_before=patterns_before,
            )

        after_scrollback = await self.tmux.capture_pane(self.pane, scrollback=500)

        exit_code: int | None = None
        if capture_exit_code:
            # Sentinel-bracketed extraction: the command-echo line (containing
            # the sentinel substring as typed) bounds the start, the sentinel
            # result line (`__TMUXLLM_EXIT_<tag>=N`) bounds the end. Everything
            # between is the command's output. This is more robust than line-
            # count diffing — the pane may have scrolled during the wait, and
            # visible- vs full-scrollback counts can't be compared.
            new_output, exit_code = _extract_by_sentinel(after_scrollback, sentinel)
        else:
            new_output = _extract_new_output(after_scrollback, before_line_count)

        return RunResult(
            stdout=new_output,
            exit_code=exit_code,
            status=status,
            pending_patterns=new_patterns,
        )

    async def send_text(self, text: str) -> None:
        """Type literal text into the pane. Does NOT submit — follow with
        `send_key("Enter")` for shell commands. Useful for interactive
        flows (answering a password prompt, typing into a REPL)."""
        await self.executor.send_text(text)

    async def send_key(self, key: str) -> None:
        """Press one named tmux key (Enter, Escape, Tab, arrows, F1-F12…).
        See `tools.NAMED_KEYS` for the accepted set."""
        await self.executor.send_key(key)

    async def send_signal(self, sig: str) -> None:
        """Signal the foreground process group. SIGINT / SIGTERM / SIGKILL."""
        await self.executor.send_signal(sig)

    async def observe(self, *, scrollback_lines: int = 200) -> Observation:
        """Snapshot the pane without driving it. Read-only."""
        scrollback = await self.tmux.capture_pane(
            self.pane,
            scrollback=scrollback_lines,
        )
        try:
            flags = await self.tmux.pane_flags(self.pane)
            current = flags.current_command
        except TmuxError:
            current = ""
        is_idle = bool(current) and (current == self._shell_name or current in _SHELL_NAMES)
        patterns = tuple(self._snapshot_pattern_names())
        return Observation(
            scrollback=scrollback,
            current_command=current,
            is_idle=is_idle,
            pending_patterns=patterns,
            epoch=self.state.epoch,
        )

    async def wait_for_idle(
        self,
        *,
        timeout_s: float = 30.0,
        settle_ms: int = 300,
    ) -> str:
        """Block until the pane settles or `timeout_s` elapses. Returns the
        status string — same discriminator as `RunResult.status`. Useful
        after a manual send_text/send_key to wait out the command without
        going through `run()`."""
        status, _ = await self._wait_for_settle(
            timeout_s=timeout_s,
            settle_ms=settle_ms,
            patterns_before=self._snapshot_pattern_names(),
        )
        return status

    async def close(self) -> None:
        """Stop the pipeline, kill the tmux server, unlink the socket.

        Idempotent — safe to call repeatedly. MCP transports can redeliver
        `shell_end` under retry semantics.
        """
        if self._closed:
            return
        self._closed = True
        self.pipeline.stop()
        if self._pipeline_task is not None:
            with contextlib.suppress(
                asyncio.CancelledError,
                TimeoutError,
                BaseExceptionGroup,
            ):
                await asyncio.wait_for(self._pipeline_task, timeout=2.0)
        await _kill_tmux_server(self._tmux_server_socket)

    # ------ internals ------

    def _snapshot_pattern_names(self) -> set[str]:
        """Set of pattern names currently present in the event log. Used to
        diff before/after a wait to decide if a NEW pattern fired."""
        names: set[str] = set()
        for ev in self.state.recent_events():
            if ev.kind is Kind.PATTERN_MATCH:
                name = ev.payload.get("name")
                if name:
                    names.add(name)
        return names

    async def _wait_for_settle(
        self,
        *,
        timeout_s: float,
        settle_ms: int,
        patterns_before: set[str],
    ) -> tuple[str, tuple[str, ...]]:
        """Wait for the pane to go quiet for `settle_ms`, or a priority pattern
        to fire, or `timeout_s` to elapse. Used by wait_for_idle() and by
        run(capture_exit_code=False) where we have no sentinel to look for."""
        settle_s = settle_ms / 1000
        try:
            async with asyncio.timeout(timeout_s):
                await wait_for_settling(
                    self.state.interrupt,
                    window_s=settle_s,
                    priority=self.state.priority,
                )
        except TimeoutError:
            new = tuple(sorted(self._snapshot_pattern_names() - patterns_before))
            return "timeout", new

        new = tuple(sorted(self._snapshot_pattern_names() - patterns_before))
        if new:
            return "pattern_prompt", new
        return "settled", ()

    async def _wait_for_sentinel(
        self,
        *,
        sentinel: str,
        timeout_s: float,
        patterns_before: set[str],
        poll_interval_s: float = 0.05,
    ) -> tuple[str, tuple[str, ...]]:
        """Poll the pane until `sentinel` appears OR a priority pattern fires
        OR `timeout_s` elapses. The sentinel is what `run(capture_exit_code=True)`
        injects — its presence in the scrollback is the reliable "command done"
        signal (reliable in a way wait_for_settle is NOT for sub-100ms
        commands that complete inside one Poller tick).

        50ms poll interval is a balance: tighter than the Poller's 100ms tick
        so we don't miss a fast exit, loose enough that the overhead of
        `tmux capture-pane` (a subprocess per poll) doesn't dominate.
        """
        deadline = asyncio.get_running_loop().time() + timeout_s
        loop = asyncio.get_running_loop()
        while loop.time() < deadline:
            # Priority pattern check happens FIRST each iteration — if sudo
            # popped a Password: prompt, we must surface that even if the
            # sentinel hasn't appeared yet (the command is blocked waiting
            # for input, so it never will).
            if self.state.priority.is_set():
                self.state.priority.clear()
                new = tuple(sorted(self._snapshot_pattern_names() - patterns_before))
                return "pattern_prompt", new

            scrollback = await self.tmux.capture_pane(self.pane, scrollback=500)
            # Match the RESULT pattern (`__TMUXLLM_EXIT_<tag>=<digits>`), not
            # the substring `sentinel` — the command-echo line the shell
            # prints when we press Enter contains the sentinel text *and*
            # the literal `$?`, which would cause a false positive on mere
            # substring-match. The =digits tail only appears AFTER the
            # command has actually run and `echo` has expanded `$?`.
            if _result_present(scrollback, sentinel):
                return "settled", ()

            try:
                await asyncio.wait_for(
                    self.state.interrupt.wait(),
                    timeout=poll_interval_s,
                )
                self.state.interrupt.clear()
            except TimeoutError:
                pass

        new = tuple(sorted(self._snapshot_pattern_names() - patterns_before))
        return "timeout", new


def _result_present(scrollback: str, sentinel: str) -> bool:
    """True iff a `<sentinel>=<digits>` line appears in scrollback — the
    shell-expanded exit code. Plain substring check is not enough: the
    command-echo line containing the literal `$?` contains the sentinel
    string too."""
    for m in _EXIT_RE.finditer(scrollback):
        if sentinel in m.group(0):
            return True
    return False


def _extract_new_output(scrollback_after: str, lines_before: int) -> str:
    """Slice the scrollback tail produced since `lines_before` was captured.

    Simple line-count diff. Used only for `run(capture_exit_code=False)`
    where we have no sentinel to key off — less reliable than sentinel
    extraction because visible- vs full-scrollback counts can diverge if
    the pane scrolls during the wait. Callers who need precision should
    leave capture_exit_code on.
    """
    lines = scrollback_after.splitlines()
    if len(lines) <= lines_before:
        return ""
    return "\n".join(lines[lines_before:]).rstrip()


def _extract_by_sentinel(scrollback: str, sentinel: str) -> tuple[str, int | None]:
    """Extract command output between the command-echo line and the sentinel.

    Walks the scrollback from the bottom up: finds the RESULT line
    (`__TMUXLLM_EXIT_<tag>=N`) first, then the nearest earlier line that
    *also* contains the sentinel text — that's the command-echo line the
    shell printed when we sent the command. Everything strictly between
    is the output.

    Two occurrences matter: the command-echo (contains sentinel literally
    because we appended `echo <sentinel>=$?`) and the RESULT echo (the
    sentinel followed by `=N`). Bottom-up to handle the edge case where
    a prior run left an old sentinel in scrollback.

    Returns (output, exit_code) or (full_scrollback, None) if no sentinel
    found at all.
    """
    lines = scrollback.splitlines()
    result_idx = -1
    exit_code: int | None = None
    for i in range(len(lines) - 1, -1, -1):
        m = _EXIT_RE.search(lines[i])
        if m and m.group(0).startswith(sentinel[: len("__TMUXLLM_EXIT_")]) and sentinel in lines[i]:
            exit_code = int(m.group(2))
            result_idx = i
            break
    if result_idx == -1:
        return scrollback.rstrip(), None

    # Walk back to the command-echo line (contains the sentinel string but
    # not a =digit result).
    cmd_echo_idx = -1
    for i in range(result_idx - 1, -1, -1):
        if sentinel in lines[i] and not _EXIT_RE.search(lines[i]):
            cmd_echo_idx = i
            break

    if cmd_echo_idx == -1:
        # No command-echo found (paste-mode inputs, or shell's echo disabled).
        # Use everything before the result as a best-effort — better than empty.
        output_lines = lines[:result_idx]
    else:
        output_lines = lines[cmd_echo_idx + 1 : result_idx]

    return "\n".join(output_lines).rstrip(), exit_code
