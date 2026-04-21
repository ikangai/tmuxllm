"""Console entry point: `tmuxllm <goal>` drives a tmux pane with an LLM agent loop."""
# ruff: noqa: T201, S603, S607  # print is the CLI UX; tmux is a hard dep with literal args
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
from typing import TYPE_CHECKING

from .agent import AgentConfig, run_agent
from .providers import list_bundled_profiles, resolve_profile

if TYPE_CHECKING:
    from .reasoner import Decision


def _spawn_session(cwd: str) -> tuple[str, str]:
    """Start a detached tmux server on a dedicated socket.

    Returns (socket_name, pane_id). Isolated from the user's own tmux.
    """
    socket = f"tmuxllm-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "tmux", "-L", socket, "-f", "/dev/null",
            "new-session", "-d", "-s", "t",
            "-c", cwd, "-x", "120", "-y", "30",
        ],
        check=True,
    )
    pane = subprocess.check_output(
        ["tmux", "-L", socket, "display-message", "-p", "-t", "t", "#{pane_id}"],
    ).decode().strip()
    return socket, pane


def _format_decision(d: Decision) -> str:
    args = " ".join(f"{k}={v!r}" for k, v in dict(d.tool_call.args).items())
    return f"{d.tool_call.name}{' ' + args if args else ''}"


def _leaf_exceptions(eg: BaseExceptionGroup) -> list[BaseException]:
    """Flatten a (possibly nested) ExceptionGroup into its leaf exceptions."""
    out: list[BaseException] = []
    for exc in eg.exceptions:
        if isinstance(exc, BaseExceptionGroup):
            out.extend(_leaf_exceptions(exc))
        else:
            out.append(exc)
    return out


def _run_agent_exit_code(cfg: AgentConfig, *, as_json: bool = False) -> int:
    """Run the agent loop and translate termination into a process exit code.

    When `as_json`, emit a single-line JSON object so another model or
    script can parse the outcome (status, summary, tokens, decisions)
    without string-matching. Process exit code:
      - 0 on status="success"
      - 1 on status="failure"/"error" (the LLM said failure, or the loop
        crashed — either way the goal did not land)
    """
    try:
        result = asyncio.run(run_agent(cfg))
    except KeyboardInterrupt:
        if as_json:
            print(json.dumps({"status": "error", "summary": "interrupted"}))
        else:
            print("interrupted", file=sys.stderr)
        return 130
    except BaseExceptionGroup as eg:
        # asyncio.TaskGroup wraps real errors. Surface the leaf message(s)
        # cleanly rather than dumping a multi-frame traceback at the user.
        messages = [f"{type(leaf).__name__}: {leaf}" for leaf in _leaf_exceptions(eg)]
        if as_json:
            print(json.dumps({"status": "error", "summary": "; ".join(messages)}))
        else:
            for m in messages:
                print(f"tmuxllm: {m}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps({
            "status": result.status,
            "summary": result.summary,
            "decisions": result.decisions,
            "tokens": result.total_usage.to_dict(),
        }))
    else:
        print(str(result))
    # Non-zero exit for non-success so shells / model tool-call wrappers
    # that branch on exit code react naturally.
    return 0 if result.status == "success" else 1


def main(argv: list[str] | None = None) -> int:
    """Parse argv, spawn or attach to a tmux pane, and run the agent loop."""
    p = argparse.ArgumentParser(
        prog="tmuxllm",
        description="Drive a tmux pane toward a goal with an LLM agent loop.",
    )
    p.add_argument("goal", help="Natural-language goal the agent should pursue.")
    p.add_argument(
        "--profile",
        default=os.environ.get("TMUXLLM_PROFILE", "claude-opus"),
        help=(
            "Provider profile: short name of a bundled profile "
            f"({', '.join(list_bundled_profiles())}) or a path to a YAML "
            "(env: TMUXLLM_PROFILE)."
        ),
    )
    p.add_argument(
        "--pane",
        default=None,
        help="Drive an existing tmux pane instead of spawning one. "
             "Use when you're already inside tmux and want to target a specific pane.",
    )
    p.add_argument(
        "--tmux-socket",
        default=None,
        help="tmux socket name for --pane. Defaults to $TMUX's socket when set.",
    )
    p.add_argument(
        "--keep",
        action="store_true",
        help="Don't tear down the auto-spawned tmux session on exit.",
    )
    p.add_argument(
        "--session-log",
        default=None,
        metavar="PATH",
        help=(
            "Path to the JSONL session replay log (events + decisions + "
            "dispatch results). Default: an auto-generated path under "
            "~/.cache/tmuxllm/. See README §Security — the log contains "
            "pane output and tool args."
        ),
    )
    p.add_argument(
        "--no-session-log",
        action="store_true",
        help="Disable the replay session log entirely (no file written).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help=(
            "Emit a single-line JSON object with status / summary / "
            "tokens / decisions instead of the human-readable "
            "'success: ...' line. For use when another model or script "
            "is invoking tmuxllm as a tool."
        ),
    )
    args = p.parse_args(argv)

    owns_session = False
    if args.pane:
        pane = args.pane
        tmux_socket = args.tmux_socket
    else:
        try:
            tmux_socket, pane = _spawn_session(str(Path.cwd()))
        except FileNotFoundError:
            print("tmux not found on PATH", file=sys.stderr)
            return 2
        owns_session = True
        print(
            f"tmuxllm: driving pane {pane} on socket {tmux_socket}\n"
            f"         attach to watch: tmux -L {tmux_socket} attach -t t",
            file=sys.stderr,
        )

    sock_dir = Path.home() / ".tmuxllm"
    sock_dir.mkdir(parents=True, exist_ok=True)
    agent_sock = sock_dir / f"{uuid.uuid4().hex[:8]}.sock"

    def on_decision(d: Decision) -> None:
        print(f"→ {_format_decision(d)}", file=sys.stderr, flush=True)

    try:
        profile_path = resolve_profile(args.profile)
    except FileNotFoundError as e:
        print(str(e), file=sys.stderr)
        if owns_session:
            subprocess.run(
                ["tmux", "-L", tmux_socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return 2

    # Replay log resolution: --no-session-log wins (explicit disable);
    # --session-log PATH pins; otherwise let AgentConfig auto-generate.
    cfg_kwargs: dict = {}
    if args.no_session_log:
        cfg_kwargs["session_log_enabled"] = False
    elif args.session_log is not None:
        cfg_kwargs["session_log_path"] = Path(args.session_log)

    cfg = AgentConfig(
        pane=pane,
        socket_path=str(agent_sock),
        goal=args.goal,
        profile_path=profile_path,
        tmux_socket=tmux_socket,
        on_decision=on_decision,
        **cfg_kwargs,
    )
    try:
        return _run_agent_exit_code(cfg, as_json=args.json)
    finally:
        if owns_session and not args.keep:
            subprocess.run(
                ["tmux", "-L", tmux_socket, "kill-server"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # tmux on macOS doesn't always unlink the socket file on kill-server.
            # /tmp/tmux-<uid>/ is tmux's hardcoded socket dir (not our choice): S108 doesn't apply.
            sock_path = Path(f"/tmp/tmux-{os.getuid()}/{tmux_socket}")  # noqa: S108
            with contextlib.suppress(FileNotFoundError):
                sock_path.unlink()


if __name__ == "__main__":
    raise SystemExit(main())
