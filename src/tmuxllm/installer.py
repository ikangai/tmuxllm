from __future__ import annotations

import importlib.resources
import os
from pathlib import Path

from .tmux import TmuxClient


def _agent_trigger_path() -> str:
    ref = importlib.resources.files("tmuxllm").joinpath("scripts/agent-trigger")
    return str(ref)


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
        env = f'TMUXLLM_SOCKET="{socket_path}" '
        cmd = f"run-shell '{env}{trigger} {kind} #{{pane_id}}'"
        await t.set_hook(pane, hook_name, cmd)
