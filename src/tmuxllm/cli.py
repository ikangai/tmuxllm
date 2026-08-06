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
import threading
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from .agent import _DEFAULT_SYSTEM_PROMPT, AgentConfig, run_agent
from .dispatch import match_skill
from .providers import list_bundled_profiles, resolve_profile
from .skills import SkillSpec, default_skill_dirs, discover_skills


def _load_dotenv() -> None:
    """Load KEY=VALUE pairs from `.env` (searched CWD-upward) into the
    environment, without overriding values already set by the shell.

    Hand-rolled to avoid pulling in `python-dotenv` for ~10 lines of
    parsing. Standard niceties supported: # comments, blank lines,
    surrounding single/double quotes. Multi-line values, escape
    sequences, and `${VAR}` substitution are out of scope — anyone who
    needs those should source the file from their shell instead.

    `os.environ.setdefault` so an explicit shell export still wins —
    useful for one-off overrides without editing the project's .env.
    No-op when no .env is found anywhere on the path to root.
    """
    cwd = Path.cwd()
    env_file: Path | None = None
    for d in (cwd, *cwd.parents):
        candidate = d / ".env"
        if candidate.is_file():
            env_file = candidate
            break
    if env_file is None:
        return
    for raw in env_file.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _load_agents_md(persona_override_path: Path | None = None) -> str:
    """Find and read AGENTS.md in precedence order.

    `persona_override_path` (Phase 5): an explicit path supplied by the
    caller — typically `<agent-dir>/AGENTS.md` for a persistent
    specialist agent. When set, it wins outright; the bundled root-agent
    persona is skipped (a specialist's persona is its own, not the
    root's). When None, fall back to the project/user/bundled precedence
    that defines the root agent's voice.

    Order:
      0. `persona_override_path` (Phase 5 specialist-agent file)
      1. project (./AGENTS.md)
      2. user (~/.config/tmuxllm/AGENTS.md)
      3. bundled (src/tmuxllm/AGENTS.md)

    Returns the first one found, or empty string if none.
    """
    if persona_override_path is not None and persona_override_path.is_file():
        return persona_override_path.read_text()
    project = Path.cwd() / "AGENTS.md"
    if project.is_file():
        return project.read_text()
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    user = Path(xdg_config) / "tmuxllm" / "AGENTS.md"
    if user.is_file():
        return user.read_text()
    bundled = Path(__file__).parent / "AGENTS.md"
    if bundled.is_file():
        return bundled.read_text()
    return ""


def _skill_inventory(skills: list[SkillSpec]) -> str:
    """Render available skills as a one-line-per-skill block for the
    root agent's system prompt. Sorted by name for determinism."""
    if not skills:
        return ""
    lines = ["Available skills (run via `tmuxllm-skill run <name>`):"]
    for s in sorted(skills, key=lambda x: x.name):
        # Truncate descriptions to keep instruction-budget bounded —
        # the LLM can `tmuxllm-skill read <name>` for full detail.
        desc = s.description.split("\n", 1)[0][:160]
        lines.append(f"- {s.name}: {desc}")
    return "\n".join(lines)


def _compose_root_agent_prompt(
    skills: list[SkillSpec],
    persona_override_path: Path | None = None,
) -> str:
    """Build the root agent's system prompt: default + AGENTS.md +
    skill inventory. Returns the composed string, suitable to pass as
    AgentConfig.system_prompt.

    `persona_override_path` (Phase 5): when set, replace the bundled
    AGENTS.md lookup with this file's content. Used by the persistent-
    agent supervisor to thread `<agent-dir>/AGENTS.md` through to the
    per-task tmuxllm invocation."""
    parts = [_DEFAULT_SYSTEM_PROMPT]
    agents_md = _load_agents_md(persona_override_path)
    if agents_md:
        parts.append(agents_md.strip())
    inventory = _skill_inventory(skills)
    if inventory:
        parts.append(inventory)
    return "\n\n".join(parts)


if TYPE_CHECKING:
    from .reasoner import Decision


def _spawn_session(cwd: str) -> tuple[str, str]:
    """Start a detached tmux server on a dedicated socket.

    Returns (socket_name, pane_id). Isolated from the user's own tmux.
    """
    socket = f"tmuxllm-{uuid.uuid4().hex[:8]}"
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
    return socket, pane


def _format_decision(d: Decision) -> str:
    args = " ".join(f"{k}={v!r}" for k, v in dict(d.tool_call.args).items())
    return f"{d.tool_call.name}{' ' + args if args else ''}"


class _Heartbeat:
    """Print `…thinking (Ns)` to stderr on a single rewriteable line
    when no decision has been emitted for `idle_threshold` seconds.

    Background daemon thread; dies with the process. Each `event()`
    erases the active heartbeat line and resets the idle timer so the
    next decision's `→` line lands on a clean column.

    Auto-disabled when stderr isn't a TTY (e.g. piped to a file by a
    script caller) — the carriage-return rewrite trick produces
    garbage in non-terminal output.
    """

    def __init__(self, idle_threshold_s: float = 3.0, tick_s: float = 1.0) -> None:
        self.idle_threshold_s = idle_threshold_s
        self.tick_s = tick_s
        self._last_event = time.monotonic()
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._line_active = False
        self._enabled = sys.stderr.isatty()

    def event(self) -> None:
        """Reset the idle timer and erase any active heartbeat line."""
        if not self._enabled:
            return
        with self._lock:
            if self._line_active:
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
                self._line_active = False
            self._last_event = time.monotonic()

    def stop(self) -> None:
        """Signal the loop to exit and clean up any active line."""
        self._stop.set()
        if self._enabled:
            with self._lock:
                if self._line_active:
                    sys.stderr.write("\r\033[K")
                    sys.stderr.flush()
                    self._line_active = False

    def _loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            with self._lock:
                elapsed = time.monotonic() - self._last_event
                if elapsed >= self.idle_threshold_s:
                    sys.stderr.write(f"\r\033[K…thinking ({int(elapsed)}s)")
                    sys.stderr.flush()
                    self._line_active = True

    def start(self) -> None:
        if not self._enabled:
            return
        threading.Thread(target=self._loop, daemon=True).start()


class _LLMCallTracer:
    """Stderr trace + end-of-run breakdown table for LLM calls.

    Subscribes via `AgentConfig.on_llm_call`. Prints one stderr line per
    call (so the user sees spend accumulating live) and accumulates
    records into a per-(component, model) bucket for the final summary.

    The breakdown answers the question "which component is spending and
    on what model?" — the trigger for this work, since cost optimisation
    requires attribution before swapping models. A model-cheaper variant
    of the Reasoner saves ~99% of spend; a model-cheaper Compactor saves
    ~1%. The table makes that ratio visible.
    """

    def __init__(self) -> None:
        # Records preserved in arrival order; the breakdown groups them
        # by (component, model) at print time.
        self._records: list = []

    def __call__(self, record) -> None:  # noqa: ANN001 - LLMCallRecord typed at use site
        self._records.append(record)
        # Lazy import — _compute_cost_usd lives in agent.py and `cli`
        # already imports `agent`. Importing inside the method keeps the
        # cost helper out of the cli module's import-time graph.
        from .agent import _compute_cost_usd  # noqa: PLC0415

        cost = _compute_cost_usd(record.model, record.usage)
        cost_str = f" cost=${cost:.4f}" if cost is not None else ""
        ok_str = "" if record.ok else f" ERROR={record.error}"
        print(
            f"[trace] {record.component} {record.model} "
            f"in={record.usage.input_tokens} out={record.usage.output_tokens} "
            f"cache_read={record.usage.cache_read_tokens} "
            f"cache_creation={record.usage.cache_creation_tokens} "
            f"elapsed={record.elapsed_s:.1f}s{cost_str}{ok_str}",
            file=sys.stderr,
            flush=True,
        )

    def emit_breakdown(self) -> None:
        """Print the per-(component, model) summary table to stderr.

        Aggregates calls, tokens, elapsed, and cost. Cost is the sum of
        per-call costs; rows where any individual call's model wasn't in
        LiteLLM's price table get a `*` marker so users know the figure
        is a lower bound, not the full picture.
        """
        if not self._records:
            return
        from .agent import _compute_cost_usd  # noqa: PLC0415

        # Group by (component, model), preserving first-seen order.
        rows: dict[tuple[str, str], dict] = {}
        for r in self._records:
            key = (r.component, r.model)
            row = rows.setdefault(
                key,
                {
                    "calls": 0,
                    "in": 0,
                    "out": 0,
                    "cache_read": 0,
                    "cache_creation": 0,
                    "elapsed": 0.0,
                    "cost": 0.0,
                    "any_unpriced": False,
                },
            )
            row["calls"] += 1
            row["in"] += r.usage.input_tokens
            row["out"] += r.usage.output_tokens
            row["cache_read"] += r.usage.cache_read_tokens
            row["cache_creation"] += r.usage.cache_creation_tokens
            row["elapsed"] += r.elapsed_s
            cost = _compute_cost_usd(r.model, r.usage)
            if cost is None:
                row["any_unpriced"] = True
            else:
                row["cost"] += cost

        print("trace summary:", file=sys.stderr)
        header = (
            f"  {'component':<10} {'model':<38} {'calls':>5} {'in':>8} "
            f"{'out':>6} {'cache_read':>10} {'elapsed':>8} {'cost':>10}"
        )
        print(header, file=sys.stderr)
        total_calls = 0
        total_in = 0
        total_out = 0
        total_cache_read = 0
        total_elapsed = 0.0
        total_cost = 0.0
        any_unpriced = False
        for (component, model), row in rows.items():
            cost_str = (
                f"${row['cost']:.4f}" + ("*" if row["any_unpriced"] else "")
                if row["cost"] > 0 or not row["any_unpriced"]
                else "n/a"
            )
            print(
                f"  {component:<10} {model:<38} {row['calls']:>5} "
                f"{row['in']:>8} {row['out']:>6} {row['cache_read']:>10} "
                f"{row['elapsed']:>7.1f}s {cost_str:>10}",
                file=sys.stderr,
            )
            total_calls += row["calls"]
            total_in += row["in"]
            total_out += row["out"]
            total_cache_read += row["cache_read"]
            total_elapsed += row["elapsed"]
            total_cost += row["cost"]
            any_unpriced |= row["any_unpriced"]
        total_cost_str = (
            f"${total_cost:.4f}" + ("*" if any_unpriced else "")
            if total_cost > 0 or not any_unpriced
            else "n/a"
        )
        print(
            f"  {'total':<10} {'':<38} {total_calls:>5} "
            f"{total_in:>8} {total_out:>6} {total_cache_read:>10} "
            f"{total_elapsed:>7.1f}s {total_cost_str:>10}",
            file=sys.stderr,
        )
        if any_unpriced:
            print(
                "  * cost partial: at least one call's model is not in LiteLLM's price table",
                file=sys.stderr,
            )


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
        print(
            json.dumps(
                {
                    "status": result.status,
                    "summary": result.summary,
                    "decisions": result.decisions,
                    "tokens": result.total_usage.to_dict(),
                    "elapsed_s": round(result.elapsed_s, 3),
                    "cost_usd": (
                        round(result.cost_usd, 6) if result.cost_usd is not None else None
                    ),
                }
            )
        )
    else:
        print(str(result))
    # Non-zero exit for non-success so shells / model tool-call wrappers
    # that branch on exit code react naturally.
    return 0 if result.status == "success" else 1


def main(argv: list[str] | None = None) -> int:
    """Parse argv, spawn or attach to a tmux pane, and run the agent loop."""
    # Project-local .env wins over an absent shell var but loses to an
    # explicit export — so users can keep API keys in `.env` without a
    # global shell export, and still one-off override via `KEY=… tmuxllm`.
    _load_dotenv()
    # Pre-argparse intercept for sub-verbs:
    #   `tmuxllm skill <verb> ...` → tmuxllm-skill
    #   `tmuxllm {spawn,list,send,wait,kill} ...` → persistent agent verbs
    # so the user only has one binary to remember. argparse's
    # positional `goal` would otherwise consume the verb as a goal.
    effective_argv = sys.argv[1:] if argv is None else argv
    if effective_argv and effective_argv[0] == "skill":
        from .skill_cli import main as skill_main

        return skill_main(effective_argv[1:])
    if effective_argv:
        from .persistent_cli import VERBS as _PERSISTENT_VERBS
        from .persistent_cli import main as persistent_main

        if effective_argv[0] in _PERSISTENT_VERBS:
            return persistent_main(effective_argv)

    p = argparse.ArgumentParser(
        prog="tmuxllm",
        description="Drive a tmux pane toward a goal with an LLM agent loop.",
    )
    p.add_argument("goal", help="Natural-language goal the agent should pursue.")
    p.add_argument(
        "--profile",
        default=os.environ.get("TMUXLLM_PROFILE", "openrouter-gemini-3.1-flash-lite"),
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
        "--trace",
        action="store_true",
        help=(
            "Print a per-LLM-call trace to stderr (one line per round-trip) "
            "and a per-(component, model) breakdown table at the end of the "
            "run. Use to attribute spend by component (reasoner vs. "
            "compactor) when evaluating cheaper-model swaps."
        ),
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
    p.add_argument(
        "--no-dispatch",
        action="store_true",
        help=(
            "Skip the intent → skill dispatch layer. By default, when "
            "given a goal that strongly matches an installed skill's "
            "name or description, tmuxllm dispatches to that skill "
            "(equivalent to running `tmuxllm-skill run <name>`) instead "
            "of spawning a fresh agent. --no-dispatch forces fresh-agent "
            "execution. Auto-skipped when --json or --pane is set."
        ),
    )
    p.add_argument(
        "--agent-persona-file",
        default=None,
        metavar="PATH",
        help=(
            "Replace the bundled root-agent AGENTS.md with the contents of "
            "PATH. Used by the persistent-agent supervisor to thread the "
            "specialist's persona (typically `<agent-dir>/AGENTS.md`) into "
            "every per-task tmuxllm invocation. When set, the project / "
            "user / bundled AGENTS.md precedence is bypassed."
        ),
    )
    args = p.parse_args(argv)

    # Discover skills once. Used both for dispatch (intent → skill
    # routing) and for the root agent's skill inventory in its system
    # prompt. Defensive try/except: a malformed SKILL.md must not
    # break the CLI for unrelated invocations.
    try:
        skills = discover_skills(default_skill_dirs())
    except Exception:  # pragma: no cover - defensive
        skills = []

    # Intent dispatch: route to a skill when one strongly matches the
    # goal. Auto-disabled for --json (callers want raw structured output)
    # and --pane (caller is driving a specific pane explicitly). The
    # match is non-destructive — falls through on no match or below
    # threshold.
    if not args.no_dispatch and not args.json and not args.pane:
        matched = match_skill(args.goal, skills)
        if matched:
            print(
                f"tmuxllm: dispatching to skill {matched.name!r} (use --no-dispatch to skip)",
                file=sys.stderr,
            )
            return subprocess.run(
                ["tmuxllm-skill", "run", matched.name],
                check=False,
            ).returncode

    # Phase 5 piece 4: persistent root agent auto-routing. If a
    # persistent agent named "root" is alive, route the unmatched
    # intent to it via send --wait so the user gets a synchronous
    # experience over the underlying async send/wait round-trip.
    # Same auto-skip conditions as dispatch: --no-dispatch, --json,
    # and --pane all bypass root-routing too.
    #
    # Backward-compatible: without a spawned root agent, the existing
    # ephemeral-fresh-agent path runs unchanged. The persistent root
    # is opt-in by being spawned (via `tmuxllm spawn root`).
    if not args.no_dispatch and not args.json and not args.pane:
        # Imported lazily so a CLI invocation that doesn't reach this
        # branch doesn't pay the import cost.
        from .persistent import is_supervisor_alive  # noqa: PLC0415

        if is_supervisor_alive("root"):
            print(
                "tmuxllm: routing via root agent "
                "(use --no-dispatch to spawn a fresh ephemeral agent instead)",
                file=sys.stderr,
            )
            return subprocess.run(
                ["tmuxllm", "send", "root", args.goal, "--wait"],
                check=False,
            ).returncode

    # No skill matched and no root agent alive (or dispatch was bypassed).
    # Spawn a fresh ephemeral agent — the legacy path. Its system prompt
    # is extended with AGENTS.md and the skill inventory so it can choose
    # to invoke a skill itself rather than do everything ad-hoc.
    persona_override = Path(args.agent_persona_file) if args.agent_persona_file else None
    if persona_override is not None and not persona_override.is_file():
        print(
            f"tmuxllm: --agent-persona-file: file not found: {persona_override}",
            file=sys.stderr,
        )
        return 2
    root_system_prompt = _compose_root_agent_prompt(skills, persona_override)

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

    heartbeat = _Heartbeat()
    heartbeat.start()

    def on_decision(d: Decision) -> None:
        heartbeat.event()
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

    # --trace: install a per-call sink that prints stderr lines live and
    # accumulates records for the end-of-run breakdown table. The sink
    # is composed with the SessionLogger inside run_agent (the JSONL log
    # always gets the records too, regardless of --trace).
    tracer: _LLMCallTracer | None = None
    if args.trace:
        tracer = _LLMCallTracer()
        cfg_kwargs["on_llm_call"] = tracer

    cfg = AgentConfig(
        pane=pane,
        socket_path=str(agent_sock),
        goal=args.goal,
        profile_path=profile_path,
        system_prompt=root_system_prompt,
        tmux_socket=tmux_socket,
        on_decision=on_decision,
        **cfg_kwargs,
    )
    try:
        return _run_agent_exit_code(cfg, as_json=args.json)
    finally:
        if tracer is not None:
            tracer.emit_breakdown()
        heartbeat.stop()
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
