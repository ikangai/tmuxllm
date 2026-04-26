"""Console entry point: `tmuxllm-skill <verb>` for skill discovery + invocation."""

# ruff: noqa: T201  # print is the CLI UX
from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    """Parse argv, dispatch to the chosen subcommand."""
    p = argparse.ArgumentParser(
        prog="tmuxllm-skill",
        description="Discover and invoke tmuxllm skills.",
    )
    subs = p.add_subparsers(dest="cmd", required=True)
    subs.add_parser("list", help="List all available skills.")
    p_read = subs.add_parser("read", help="Print a skill's SKILL.md to stdout.")
    p_read.add_argument("name")
    p_run = subs.add_parser("run", help="Invoke a skill by name.")
    p_run.add_argument("name")
    p_run.add_argument("args", nargs="*", help="Forwarded to the skill.")
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would happen without executing.",
    )
    args = p.parse_args(argv)

    print(
        f"tmuxllm-skill: subcommand '{args.cmd}' not yet implemented",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
