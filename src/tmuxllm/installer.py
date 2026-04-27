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
    os.makedirs(Path(socket_path).parent, exist_ok=True)
    trigger = _agent_trigger_path()
    await t.set_option(pane, "monitor-activity", "on")
    await t.set_option(pane, "monitor-silence", "1")
    await t.set_option(pane, "monitor-bell", "on")
    for hook_name, kind in [
        ("alert-activity", "activity"),
        ("alert-silence", "silence"),
        ("alert-bell", "bell"),
    ]:
        cmd = _build_hook_cmd(kind=kind, trigger=trigger, socket_path=socket_path)
        await t.set_hook(pane, hook_name, cmd)
    # Send shell-init AFTER hooks are installed so any pane activity it
    # generates flows through the same monitoring pipeline as agent work.
    await _normalise_pane_shell(t, pane)
