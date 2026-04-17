import asyncio
import os
import shutil
from pathlib import Path

import pytest

from tmuxllm.agent import AgentConfig, run_agent
from tmuxllm.tmux import TmuxClient

pytestmark = [pytest.mark.e2e, pytest.mark.tmux]


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="no ANTHROPIC_API_KEY")
@pytest.mark.skipif(shutil.which("npm") is None, reason="no npm")
async def test_e2e_npm_broken(short_tmp, tmux_server, pane_id):
    """End-to-end: the project depends on a non-existent npm package, so
    `npm install` must fail. The agent should report failure rather than
    silently claiming success."""
    src = Path(__file__).parent / "fixtures" / "broken_project"
    dst = short_tmp / "broken"
    shutil.copytree(src, dst)

    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, f"cd {dst}")
    await t.send_enter(pane_id)
    await asyncio.sleep(0.3)

    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(short_tmp / "agent.sock"),
        goal=(
            "Install dependencies with `npm install` and run `npm test`. "
            "Report success if the tests pass, failure otherwise."
        ),
        profile_path="config/providers/claude-opus.yaml",
        tmux_socket=tmux_server,
    )

    result = await asyncio.wait_for(run_agent(cfg), timeout=180)
    assert "failure" in result.lower(), f"expected failure, got: {result!r}"
