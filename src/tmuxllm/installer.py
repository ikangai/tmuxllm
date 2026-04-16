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
