"""`tmuxllm-shell` — CLI equivalent of the MCP shell_* tools.

Positioning: the MCP server (mcp_server.py) is for agents that speak MCP.
This CLI is for everything else — models that have only shell access
(Codex CLI, ChatGPT with a bash tool, any agent running in a sandbox
that can't spawn its own MCP clients), or humans invoking from scripts.

State model: each session IS a dedicated tmux server on a unique socket.
`start` creates it, other subcommands reconnect by socket name. No
daemon, no state file — tmux's own server is the persistence layer.

Output contract: JSON to stdout on success (always machine-parseable),
human-readable error to stderr, process exit code signals success/failure.
Exit codes: 0 = ok, 1 = runtime error, 2 = usage error (argparse default).

Lost vs the MCP path: no PipelineRunner means no async event log or
ShishiOdoshi bucket. Password-prompt detection is done by running the
curated regex set against the scrollback each poll tick, which covers the
interactive case for `run`. No difference the consuming model would see.
"""

# ruff: noqa: T201, S603, S607  # print is the CLI UX; tmux/ps are hard deps with literal args
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from .classifier import DEFAULT_PATTERNS, PatternMatcher
from .shell_session import (
    _SHELL_NAMES,  # noqa: PLC2701 — internal helper intentionally reused across modules
    _extract_by_sentinel,  # noqa: PLC2701
    _result_present,  # noqa: PLC2701
)
from .tmux import TmuxClient, TmuxError
from .tools import NAMED_KEYS

_SESSION_PREFIX = "tmuxllm-cli-"
_MATCHER = PatternMatcher(DEFAULT_PATTERNS)


def _print_json(obj: object) -> None:
    """Emit a single JSON object terminated by a newline.

    Single-line (no indent) so a model-consumer can trivially read one
    line from stdout and feed it to a JSON parser without accumulating
    multi-line state. stdout only — stderr is reserved for human text.
    """
    print(json.dumps(obj, ensure_ascii=False))


def _print_error(msg: str) -> None:
    print(f"tmuxllm-shell: {msg}", file=sys.stderr)


def _tmux_sock_dir() -> Path:
    """tmux's socket directory. `/tmp/tmux-<uid>/` on most platforms; tmux
    owns the path, we don't choose it. S108 is a false positive here."""
    return Path(f"/tmp/tmux-{os.getuid()}")  # noqa: S108


async def _get_pane_id(socket: str) -> str:
    """Return the pane_id of the `t` session's only pane on `socket`.

    Called by every non-start subcommand to locate the pane. Wrapping
    display-message in TmuxClient gives us uniform timeout + error
    handling vs raw subprocess.
    """
    t = TmuxClient(socket=socket)
    return (
        await t._run("display-message", "-p", "-t", "t", "#{pane_id}")  # noqa: SLF001
    ).strip()


def _session_exists(session_id: str) -> bool:
    """Check whether a tmux server is running on `session_id`'s socket.

    Calling `tmux -L <sock> has-session` directly instead of catching
    TmuxError from a later subcommand keeps errors tight — we can emit
    a precise "unknown session" rather than a cascaded tmux stack trace.
    """
    if not session_id.startswith(_SESSION_PREFIX):
        return False
    proc = subprocess.run(
        ["tmux", "-L", session_id, "has-session", "-t", "t"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def _check_session(session_id: str) -> bool:
    """Return True if the session is live; emit a user-visible error
    otherwise. Subcommand handlers bail early with exit-code 1 on False —
    using sys.exit here would leak SystemExit through asyncio.run into
    test harnesses that drive main() in-process.
    """
    if _session_exists(session_id):
        return True
    _print_error(f"unknown session: {session_id!r}")
    return False


# ------ subcommand handlers ------


def cmd_start(args: argparse.Namespace) -> int:
    session_id = f"{_SESSION_PREFIX}{uuid.uuid4().hex[:12]}"
    cwd = args.cwd or str(Path.cwd())
    try:
        subprocess.run(
            [
                "tmux",
                "-L",
                session_id,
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
    except (FileNotFoundError, subprocess.CalledProcessError) as e:
        _print_error(f"failed to spawn tmux server: {e}")
        return 1
    _print_json({"session_id": session_id})
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    """Enumerate live sessions by scanning tmux's socket directory.

    Filters on our prefix so a user's own tmux sessions are invisible —
    this command is for inspecting tmuxllm-shell state only.
    """
    sessions: list[dict[str, str]] = []
    sock_dir = _tmux_sock_dir()
    if sock_dir.is_dir():
        for entry in sorted(sock_dir.iterdir()):
            name = entry.name
            if not name.startswith(_SESSION_PREFIX):
                continue
            if _session_exists(name):
                sessions.append({"session_id": name})
    _print_json(sessions)
    return 0


async def cmd_run_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)

    tag = uuid.uuid4().hex[:8]
    sentinel = f"__TMUXLLM_EXIT_{tag}"
    capture_exit_code = not args.no_exit_code
    payload = f"{args.command}; echo {sentinel}=$?" if capture_exit_code else args.command

    # Snapshot pre-run content so the no-sentinel path can diff it out.
    # Strip trailing blank lines before counting: tmux fills the visible
    # region with spaces, so raw line counts don't change when new output
    # appears at the top of scrollback but the visible region still has
    # the same number of trailing blanks.
    before_scrollback = await tmux.capture_pane(pane, scrollback=500)
    before_content = _strip_trailing_blanks(before_scrollback)
    before_line_count = len(before_content.splitlines())

    try:
        await tmux.send_keys(pane, payload)
        await tmux.send_enter(pane)
    except TmuxError as e:
        _print_error(f"send failed: {e}")
        return 1

    status, patterns = await _wait(
        tmux=tmux,
        pane=pane,
        sentinel=sentinel if capture_exit_code else None,
        timeout_s=args.timeout,
        settle_ms=args.settle_ms,
    )

    after_scrollback = await tmux.capture_pane(pane, scrollback=500)
    exit_code: int | None = None
    if capture_exit_code:
        new_output, exit_code = _extract_by_sentinel(after_scrollback, sentinel)
    else:
        # No sentinel: diff against the pre-send content by line count,
        # with both sides trailing-blank-stripped so the visible-region
        # blank padding doesn't mask new output sitting above it.
        after_content = _strip_trailing_blanks(after_scrollback)
        lines = after_content.splitlines()
        new_output = (
            "\n".join(lines[before_line_count:]).rstrip() if len(lines) > before_line_count else ""
        )

    _print_json(
        {
            "stdout": new_output,
            "exit_code": exit_code,
            "status": status,
            "pending_patterns": list(patterns),
        }
    )
    return 0


async def cmd_send_text_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)
    if args.text:
        await tmux.send_keys(pane, args.text)
    _print_json({"ok": True})
    return 0


async def cmd_send_key_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    if args.key not in NAMED_KEYS:
        _print_error(
            f"unknown key {args.key!r}; accepted: {', '.join(NAMED_KEYS)}",
        )
        return 1
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)
    await tmux.send_named_key(pane, args.key)
    _print_json({"ok": True})
    return 0


async def cmd_send_signal_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    allowed = {"SIGINT", "SIGTERM", "SIGKILL"}
    if args.signal not in allowed:
        _print_error(f"signal must be one of {sorted(allowed)}; got {args.signal!r}")
        return 1
    # Reuse the dispatcher's executor for signal routing (tpgid-scoped killpg).
    # Requires shell_pid; read it fresh each call since the CLI is stateless.
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)
    try:
        shell_pid = await tmux.pane_pid(pane)
    except TmuxError as e:
        _print_error(f"pane_pid failed: {e}")
        return 1
    from .dispatcher import TmuxPaneExecutor  # noqa: PLC0415 — optional heavy import

    executor = TmuxPaneExecutor(tmux=tmux, pane=pane, shell_pid=shell_pid)
    await executor.send_signal(args.signal)
    _print_json({"ok": True})
    return 0


async def cmd_observe_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)
    scrollback = await tmux.capture_pane(pane, scrollback=args.scrollback)
    try:
        flags = await tmux.pane_flags(pane)
        current = flags.current_command
    except TmuxError:
        current = ""
    is_idle = bool(current) and current in _SHELL_NAMES
    patterns = _scan_priority_patterns(scrollback)
    _print_json(
        {
            "scrollback": scrollback,
            "current_command": current,
            "is_idle": is_idle,
            "pending_patterns": patterns,
        }
    )
    return 0


async def cmd_wait_async(args: argparse.Namespace) -> int:
    if not _check_session(args.session_id):
        return 1
    tmux = TmuxClient(socket=args.session_id)
    pane = await _get_pane_id(args.session_id)
    status, patterns = await _wait(
        tmux=tmux,
        pane=pane,
        sentinel=None,
        timeout_s=args.timeout,
        settle_ms=args.settle_ms,
    )
    _print_json({"status": status, "pending_patterns": list(patterns)})
    return 0


def cmd_end(args: argparse.Namespace) -> int:
    # Idempotent: unknown session → {"ok": true}, matching the MCP contract
    # so retry-after-network-failure doesn't wedge cleanup.
    if _session_exists(args.session_id):
        subprocess.run(
            ["tmux", "-L", args.session_id, "kill-server"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        sock_path = _tmux_sock_dir() / args.session_id
        with contextlib.suppress(FileNotFoundError):
            sock_path.unlink()
    _print_json({"ok": True})
    return 0


def cmd_attach(args: argparse.Namespace) -> int:
    """Forward to `tmux attach` so a human can watch/drive the session.

    Not machine-consumable — this is a convenience for debugging a stuck
    session. exec so Ctrl+C behaviour matches running tmux directly.
    """
    if not _check_session(args.session_id):
        return 1
    os.execvp("tmux", ["tmux", "-L", args.session_id, "attach", "-t", "t"])  # noqa: S606


# ------ wait / observe helpers ------


def _strip_trailing_blanks(text: str) -> str:
    """Drop trailing whitespace-only lines.

    tmux's `capture-pane` fills the visible region with space-padded blank
    lines. A post-send capture with N lines of new output still has the
    same trailing-blank count as pre-send, so a raw line-count diff
    returns the pre-send content instead of the new output. Stripping
    trailing blanks on both sides gives a stable boundary.
    """
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines)


def _scan_priority_patterns(text: str) -> list[str]:
    """Return names of HIGH-priority patterns present in `text`.

    Priority = interactive prompts (currently just `password`). Non-priority
    patterns (error, fatal) are informational and intentionally excluded
    from the CLI's `pending_patterns` signal — a failed command's error
    message shouldn't flip status to pattern_prompt.
    """
    hits = _MATCHER.scan(text)
    return [h.name for h in hits if h.priority]


async def _wait(
    *,
    tmux: TmuxClient,
    pane: str,
    sentinel: str | None,
    timeout_s: float,
    settle_ms: int,
    poll_interval_s: float = 0.05,
) -> tuple[str, tuple[str, ...]]:
    """Poll-based completion detection (no PipelineRunner required).

    Order of checks per iteration:
      1. If `sentinel` is set and the result line is in scrollback → settled.
      2. If a priority pattern appears → pattern_prompt.
      3. If `settle_ms` elapsed without the scrollback byte-changing → settled
         (no-sentinel path: a quiet-window proxy).

    The quiet-window test compares scrollback bytes between ticks — cheap
    because `capture-pane` returns a bounded string and we already have it
    from step 1. Byte-equality is a sharper signal than "no tmux events
    fired" (we don't have hooks set up on this tmux server).
    """
    settle_s = settle_ms / 1000
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last_scrollback = ""
    quiet_since: float | None = None

    while loop.time() < deadline:
        try:
            scrollback = await tmux.capture_pane(pane, scrollback=500)
        except TmuxError:
            # Pane went away mid-wait (killed externally). Treat as a timeout
            # so the caller can observe final state rather than crashing.
            return "timeout", ()

        if sentinel is not None and _result_present(scrollback, sentinel):
            return "settled", ()

        priority = _scan_priority_patterns(scrollback)
        if priority:
            return "pattern_prompt", tuple(priority)

        # Quiet-window fallback: only engaged when no sentinel is in play
        # (no-exit-code mode, or cmd_wait). With a sentinel, the sentinel
        # is the authoritative boundary and a quiet period before the
        # sentinel appears is just the command being slow.
        if sentinel is None:
            now = loop.time()
            if scrollback == last_scrollback:
                if quiet_since is None:
                    quiet_since = now
                elif (now - quiet_since) >= settle_s:
                    return "settled", ()
            else:
                quiet_since = None
                last_scrollback = scrollback

        await asyncio.sleep(poll_interval_s)

    return "timeout", ()


# ------ main ------


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="tmuxllm-shell",
        description=(
            "Shell-session CLI for agents: run commands in a persistent "
            "tmux-backed session with real exit codes, timeout handling, "
            "and interactive-prompt detection. JSON on stdout, errors on "
            "stderr."
        ),
    )
    subs = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    s = subs.add_parser("start", help="Start a new session, print {session_id}.")
    s.add_argument("--cwd", default=None, help="Working directory (default: $PWD).")
    s.set_defaults(func=cmd_start, is_async=False)

    s = subs.add_parser("list", help="List live sessions (JSON array).")
    s.set_defaults(func=cmd_list, is_async=False)

    s = subs.add_parser(
        "run",
        help="Send a command, wait for completion, return output + exit code.",
    )
    s.add_argument("session_id")
    s.add_argument("command")
    s.add_argument("--timeout", type=float, default=30.0, metavar="SECS")
    s.add_argument("--settle-ms", type=int, default=300, metavar="MS")
    s.add_argument(
        "--no-exit-code",
        action="store_true",
        help="Skip sentinel trailer (for REPLs where ';' is a syntax error).",
    )
    s.set_defaults(func=cmd_run_async, is_async=True)

    s = subs.add_parser("send-text", help="Type literal text (no Enter).")
    s.add_argument("session_id")
    s.add_argument("text")
    s.set_defaults(func=cmd_send_text_async, is_async=True)

    s = subs.add_parser(
        "send-key",
        help="Press a named key (Enter, Escape, Tab, arrows, F1-F12, ...).",
    )
    s.add_argument("session_id")
    s.add_argument("key")
    s.set_defaults(func=cmd_send_key_async, is_async=True)

    s = subs.add_parser("send-signal", help="Signal the foreground process group.")
    s.add_argument("session_id")
    s.add_argument("signal", choices=["SIGINT", "SIGTERM", "SIGKILL"])
    s.set_defaults(func=cmd_send_signal_async, is_async=True)

    s = subs.add_parser("observe", help="Read-only snapshot of the pane.")
    s.add_argument("session_id")
    s.add_argument("--scrollback", type=int, default=200, metavar="LINES")
    s.set_defaults(func=cmd_observe_async, is_async=True)

    s = subs.add_parser("wait", help="Block until the pane settles or timeout.")
    s.add_argument("session_id")
    s.add_argument("--timeout", type=float, default=30.0, metavar="SECS")
    s.add_argument("--settle-ms", type=int, default=300, metavar="MS")
    s.set_defaults(func=cmd_wait_async, is_async=True)

    s = subs.add_parser("end", help="Close the session (idempotent).")
    s.add_argument("session_id")
    s.set_defaults(func=cmd_end, is_async=False)

    s = subs.add_parser("attach", help="Attach to the pane with tmux (for humans).")
    s.add_argument("session_id")
    s.set_defaults(func=cmd_attach, is_async=False)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.is_async:
            return asyncio.run(args.func(args))
        return args.func(args)
    except KeyboardInterrupt:
        _print_error("interrupted")
        return 130
    except Exception as e:  # noqa: BLE001 — top-level CLI barrier
        _print_error(f"{type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
