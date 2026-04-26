"""Console entry point: `tmuxllm-skill <verb>` for skill discovery + invocation."""

# ruff: noqa: T201  # print is the CLI UX
from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
from pathlib import Path

from .skills import discover_skills


def _skill_dirs() -> list[Path]:
    """[bundled, user] skill dirs in discovery order.

    `TMUXLLM_SKILLS_DIR` overrides both for testing.
    """
    override = os.environ.get("TMUXLLM_SKILLS_DIR")
    if override:
        return [Path(override)]
    bundled = Path(__file__).parent / "skills"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    user = Path(xdg) / "tmuxllm" / "skills"
    return [bundled, user]


def _cmd_list() -> int:
    skills = discover_skills(_skill_dirs())
    if not skills:
        print("(no skills found)", file=sys.stderr)
        return 0
    width = max(len(s.name) for s in skills)
    for s in sorted(skills, key=lambda x: x.name):
        print(f"{s.name:<{width}}  {s.description}")
    return 0


def _cmd_read(name: str) -> int:
    for s in discover_skills(_skill_dirs()):
        if s.name == name:
            print((s.path / "SKILL.md").read_text(), end="")
            return 0
    print(f"tmuxllm-skill: no such skill: {name}", file=sys.stderr)
    return 1


def _cmd_run(name: str, args: list[str], *, dry_run: bool) -> int:
    skill = next(
        (s for s in discover_skills(_skill_dirs()) if s.name == name),
        None,
    )
    if skill is None:
        print(f"tmuxllm-skill: no such skill: {name}", file=sys.stderr)
        return 1
    run_sh = skill.path / "run.sh"
    if run_sh.exists():
        cmd = ["bash", str(run_sh), *args]
        if dry_run:
            print(" ".join(shlex.quote(c) for c in cmd))
            return 0
        return subprocess.run(cmd, check=False).returncode

    # Prompt-only skill: construct a tmuxllm goal from body + args.
    goal = f"{skill.body.strip()}\n\n## Goal\n{' '.join(args)}".strip()
    if dry_run:
        print(f"tmuxllm --json {shlex.quote(goal)}")
        return 0
    return subprocess.run(
        ["tmuxllm", "--json", goal],
        check=False,
    ).returncode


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

    if args.cmd == "list":
        return _cmd_list()
    if args.cmd == "read":
        return _cmd_read(args.name)
    if args.cmd == "run":
        return _cmd_run(args.name, args.args, dry_run=args.dry_run)
    print(
        f"tmuxllm-skill: subcommand '{args.cmd}' not yet implemented",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
