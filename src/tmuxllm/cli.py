from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from pathlib import Path

from .agent import AgentConfig, run_agent


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="tmuxllm",
        description="Drive a tmux pane toward a goal with an LLM agent loop.",
    )
    p.add_argument(
        "--pane",
        default=os.environ.get("TMUX_PANE"),
        help="Target tmux pane id (e.g. %%0). Defaults to $TMUX_PANE when run inside tmux.",
    )
    p.add_argument(
        "--goal",
        required=True,
        help="Natural-language goal the agent should pursue.",
    )
    p.add_argument(
        "--profile",
        default="config/providers/claude-opus.yaml",
        help="Path to a provider profile YAML.",
    )
    args = p.parse_args(argv)

    if not args.pane:
        print(
            "--pane required (or run inside tmux so $TMUX_PANE is set)",
            file=sys.stderr,
        )
        return 2

    sock_dir = Path.home() / ".tmuxllm"
    sock_dir.mkdir(parents=True, exist_ok=True)
    sock = sock_dir / f"{uuid.uuid4().hex[:8]}.sock"

    cfg = AgentConfig(
        pane=args.pane,
        socket_path=str(sock),
        goal=args.goal,
        profile_path=args.profile,
    )
    result = asyncio.run(run_agent(cfg))
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
