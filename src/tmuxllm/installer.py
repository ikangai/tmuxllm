from __future__ import annotations

import importlib.resources
import os
import shlex
from pathlib import Path

from .tmux import TmuxClient


def _agent_trigger_path() -> str:
    ref = importlib.resources.files("tmuxllm").joinpath("scripts/agent-trigger")
    return str(ref)


def _build_hook_cmd(*, kind: str, trigger: str, socket_path: str) -> str:
    """Build the tmux `run-shell 'CMD'` string that fires agent-trigger.

    Uses shlex.quote on user-supplied paths so spaces / single quotes don't
    break the surrounding single-quote wrapping tmux uses for run-shell.
    """
    env = f"TMUXLLM_SOCKET={shlex.quote(socket_path)}"
    inner = f"{env} {shlex.quote(trigger)} {kind} #{{pane_id}}"
    # tmux's run-shell expects a single string arg; wrap in single quotes,
    # escaping any single quotes that shlex.quote already produced (they close
    # our outer wrapper).
    wrapped = inner.replace("'", "'\\''")
    return f"run-shell '{wrapped}'"


async def _normalise_pane_shell(t: TmuxClient, pane: str) -> None:
    """Disable shell features that fight tmuxllm's literal-mode keystrokes.

    Specifically:

    - **Bracketed paste mode** (bash/zsh readline): wraps multi-line input
      in `\\e[200~`/`\\e[201~` sequences. Combined with `tmux send-keys
      -l`, this can corrupt multi-line content (heredocs, multi-line
      string literals) — pane logs from broken runs show doubled-first-
      character lines like `nname: codebase-journal`. Turning it off via
      readline / ZLE makes literal-mode multi-line input reliable.
    - **zsh autosuggestions**: ghost-text suggestions that appear inline
      as you type can accumulate as visual artifacts in pane captures
      and confuse the LLM's observation of pane state. Disabled if the
      plugin is loaded.

    The init command is a single line of shell that runs at the start of
    every agent's pane. Each piece is `2>/dev/null`'d so a shell that
    doesn't recognise the syntax (e.g. `bind` doesn't exist in fish)
    fails silently rather than spamming the pane.

    Trailing `clear` leaves the pane visually empty for the LLM's first
    observation — the init line itself disappears.
    """
    init_cmd = (
        "bind 'set enable-bracketed-paste off' 2>/dev/null; "
        "unset zle_bracketed_paste 2>/dev/null; "
        '[ -n "$ZSH_AUTOSUGGEST_STRATEGY" ] && _zsh_autosuggest_disable 2>/dev/null; '
        "clear"
    )
    await t.send_keys(pane, init_cmd)
    await t.send_named_key(pane, "Enter")


async def install_pane_hooks(t: TmuxClient, pane: str, *, socket_path: str) -> None:
    """Wire the pane to the agent's edge-signal pipeline.

    Routes every byte the pane emits through the bundled pane-output-
    trigger via tmux's `pipe-pane`. The trigger writes the byte to the
    pane log (preserving alt-screen retention) AND emits a debounced
    `activity <pane>` line to `socket_path`, where `HookListener` is
    waiting. tmux only allows one pipe-pane per pane, so retention and
    activity-trigger are necessarily combined.

    Replaces the previous alert-activity / alert-silence / alert-bell
    hook setup, which never fired in production: tmux's monitor-activity
    only triggers an alert on non-current windows of attached clients,
    and the agent runs single-pane detached. See
    `docs/plans/2026-04-29-sensor-stall-investigation.md`.
    """
    os.makedirs(Path(socket_path).parent, exist_ok=True)
    # ensure_pane_log with a socket_path installs the combined log +
    # activity-trigger pipe-pane. Must run BEFORE _normalise_pane_shell
    # — the latter calls send_keys which calls ensure_pane_log() without
    # a socket_path; idempotency would then short-circuit and we'd never
    # install the trigger. Order matters.
    await t.ensure_pane_log(pane, socket_path=socket_path)
    await _normalise_pane_shell(t, pane)
