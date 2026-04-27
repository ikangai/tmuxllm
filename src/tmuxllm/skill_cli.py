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
    """Discovery roots, lowest-precedence first (later dirs win on name conflict).

    Order: bundled (in-package) → user (`$XDG_DATA_HOME/tmuxllm/skills/`) →
    project-local (`./.tmuxllm/skills/` relative to cwd). Project-local
    skills shadow user skills, which shadow bundled.

    `TMUXLLM_SKILLS_DIR` overrides all three (test isolation).
    """
    override = os.environ.get("TMUXLLM_SKILLS_DIR")
    if override:
        return [Path(override)]
    bundled = Path(__file__).parent / "skills"
    xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    user = Path(xdg_data) / "tmuxllm" / "skills"
    project = Path.cwd() / ".tmuxllm" / "skills"
    return [bundled, user, project]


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


def _user_library_dir() -> Path:
    """The user-level skill library: `$XDG_DATA_HOME/tmuxllm/skills/`."""
    xdg_data = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg_data) / "tmuxllm" / "skills"


def _staging_dir() -> Path:
    """Draft staging: `$XDG_STATE_HOME/tmuxllm/skill-staging/`.

    Drafts live here while being authored / refined. They move to the
    user library after a successful first run. See `system/author-skill`.
    """
    xdg_state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(xdg_state) / "tmuxllm" / "skill-staging"


def _project_library_dir() -> Path:
    """Project-local library, relative to cwd: `./.tmuxllm/skills/`."""
    return Path.cwd() / ".tmuxllm" / "skills"


def _cmd_init(*, project: bool) -> int:
    """Idempotently create the directory tree for skill authoring.

    Creates the user library (`$XDG_DATA_HOME/tmuxllm/skills/`) and the
    draft staging directory (`$XDG_STATE_HOME/tmuxllm/skill-staging/`).
    With `--project`, also creates `./.tmuxllm/skills/` in the current
    working directory.

    Safe to re-run: existing directories are reported as `exists` rather
    than recreated. Does not touch `skill-history.jsonl` — that file is
    created lazily by the first commit from `system/author-skill`.
    """
    targets: list[tuple[str, Path]] = [
        ("user library", _user_library_dir()),
        ("staging", _staging_dir()),
    ]
    if project:
        targets.append(("project library", _project_library_dir()))

    width = max(len(label) for label, _ in targets)
    for label, path in targets:
        existed = path.exists()
        path.mkdir(parents=True, exist_ok=True)
        status = "exists" if existed else "created"
        print(f"[init] {label:<{width}}  {path}  {status}")
    return 0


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
    p_init = subs.add_parser(
        "init",
        help="Create the user library + staging directory tree (idempotent).",
    )
    p_init.add_argument(
        "--project",
        action="store_true",
        help="Also create ./.tmuxllm/skills/ relative to cwd.",
    )
    args = p.parse_args(argv)

    if args.cmd == "list":
        return _cmd_list()
    if args.cmd == "read":
        return _cmd_read(args.name)
    if args.cmd == "run":
        return _cmd_run(args.name, args.args, dry_run=args.dry_run)
    if args.cmd == "init":
        return _cmd_init(project=args.project)
    print(
        f"tmuxllm-skill: subcommand '{args.cmd}' not yet implemented",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
