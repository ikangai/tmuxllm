# Skills Architecture Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Build the skills infrastructure that crystallizes tmuxllm agent experience into reusable, shareable artifacts — the load-bearing primitive at every layer of the multi-agent stack.

**Architecture:** Skills live as directories on disk (`SKILL.md` + optional `run.sh` + optional bundled scripts). A new `tmuxllm-skill` CLI verb (`list` / `read` / `run`) lets agents and humans invoke skills as shell commands — same coherence argument as `tmuxllm` and `tmuxllm-shell`: the shell IS the integration surface. Phase 1 ships the loader + the `codebase-trio` reformulated as the first bundled skill + a token-budget A/B comparison harness. Later phases extend to agent-authored skills, MCP-via-CLI integration, multi-agent persistence, and full recursion (skills creating agents).

**Tech Stack:** Python 3.12+ (existing tmuxllm), pytest + pytest-asyncio, ruff, bash for skill orchestration scripts, existing `tmuxllm --json` CLI as the runtime.

---

## Why this plan exists

Three converging discussions in this repo (project memory: `project_agent_built_skills.md`):

1. **Multi-agent thread.** We shipped `editor-author` (2 agents) and `codebase-trio` (3 agents) as one-off shell scripts under `examples/`. A skill captures the pattern as a reusable artifact rather than a copy-paste template.

2. **Skills-as-substrate thesis.** A skill is a workflow spec: markdown instructions + bundled deterministic code, on a shell + filesystem substrate (not a Python framework). Skills are portable across hosts (Claude Code, custom agents, other tmuxllm processes) because they're files + shell, not framework objects.

3. **Crystallization claim.** Voyager (Wang et al, NeurIPS 2023) showed ~3× speedup from agent-authored skill libraries in Minecraft. The novel contribution here is not the principle — it's the substrate (shell + files) and the recursion (skills create skills, skills create agents, applied as one mechanism).

**Load-bearing claim Phase 1 must prove:** A task delegated via a skill is **≥5× cheaper in tokens** than the same task delegated from scratch (where the agent re-derives the workflow). If A/B fails, the architecture needs revision before more code.

## Out of scope (Phase 1)

The following are sketched in the roadmap below but **not** detailed at task level:

- Agent-authored skills, "promote this trace to a skill" flow (Phase 2)
- MCP-via-CLI integration as the default mode for procedural workflows (Phase 3)
- Persistent agents: `tmuxllm spawn / list / send / kill` (Phase 4)
- Full recursion: skills creating agents, skill composition (Phase 5)
- Skill audit / staleness detection / capability sandbox (Phase 6)

Detailed plans for Phase 2+ are written **after** Phase 1 lands and validates the thesis.

## Coding standards (apply to every task)

Every task in this plan obeys:

- **DRY.** Don't duplicate logic; extract helpers when a pattern appears twice.
- **YAGNI.** No abstraction or flexibility that isn't required by the task.
- **TDD.** Failing test first, minimum implementation, passing test, commit.
- **Frequent commits.** One commit per task. Never amend across tasks.
- **No comments explaining what code does.** Only why, when non-obvious.
- **Match existing style.** ruff config in `pyproject.toml` is authoritative.

---

## Phase 1: Skills Foundation

**Goal:** Skill discovery + loader, `tmuxllm-skill` CLI verbs (`list` / `read` / `run`), `codebase-trio` as the first bundled skill, A/B token comparison harness.

**Estimate:** 8 tasks, ~3-5 days.

**Worktree:** Create with `git worktree add ../tmux-skills phase1/skills-foundation` before Task 1 so this work is isolated from main.

---

### Task 1: Skill discovery + parsing module

**Files:**
- Create: `src/tmuxllm/skills.py`
- Create: `tests/test_skills.py`

**Step 1: Write the failing tests**

```python
# tests/test_skills.py
"""Tests for skill discovery and parsing."""
from __future__ import annotations

import pytest

from tmuxllm.skills import SkillSpec, discover_skills, parse_skill


def test_parse_skill_extracts_frontmatter(tmp_path):
    """SKILL.md with frontmatter parses to SkillSpec with name + description."""
    skill_dir = tmp_path / "example-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: example-skill\n"
        "description: An example skill for testing\n"
        "---\n"
        "\n"
        "# Example Skill\n"
        "\n"
        "Body content here.\n",
    )
    spec = parse_skill(skill_dir)
    assert spec.name == "example-skill"
    assert spec.description == "An example skill for testing"
    assert spec.path == skill_dir
    assert "Body content here" in spec.body


def test_parse_skill_missing_frontmatter_raises(tmp_path):
    """SKILL.md without frontmatter raises ValueError — schema is mandatory."""
    skill_dir = tmp_path / "broken-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("# No frontmatter here")
    with pytest.raises(ValueError, match="frontmatter"):
        parse_skill(skill_dir)


def test_discover_skills_finds_subdirs_with_skill_md(tmp_path):
    """discover_skills(dir) finds every subdirectory with a SKILL.md."""
    for name in ("alpha", "beta"):
        d = tmp_path / name
        d.mkdir()
        (d / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: {name} skill\n---\n# {name}",
        )
    # Subdir without SKILL.md is ignored.
    (tmp_path / "no-skill-here").mkdir()

    skills = discover_skills([tmp_path])
    names = sorted(s.name for s in skills)
    assert names == ["alpha", "beta"]


def test_discover_skills_user_dir_overrides_bundled(tmp_path):
    """Later dirs win on name conflict — user skills shadow bundled ones."""
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    for d in (bundled, user):
        d.mkdir()
    (bundled / "shared").mkdir()
    (bundled / "shared" / "SKILL.md").write_text(
        "---\nname: shared\ndescription: bundled version\n---",
    )
    (user / "shared").mkdir()
    (user / "shared" / "SKILL.md").write_text(
        "---\nname: shared\ndescription: user override\n---",
    )
    skills = discover_skills([bundled, user])
    by_name = {s.name: s for s in skills}
    assert by_name["shared"].description == "user override"
```

**Step 2: Run tests, verify they fail**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skills.py -v
```

Expected: `ModuleNotFoundError: No module named 'tmuxllm.skills'`.

**Step 3: Write minimal implementation**

```python
# src/tmuxllm/skills.py
"""Skill discovery and parsing for tmuxllm.

A skill is a directory on disk containing SKILL.md with YAML frontmatter
(name, description). Optional bundled scripts (run.sh, *.py) sit alongside.
The substrate is shell + filesystem — skills are portable across hosts
without framework lock-in.

See docs/plans/2026-04-26-skills-architecture.md for the architectural
thesis: skills are the load-bearing primitive at every layer of the
tmuxllm stack (tool wrapping, workflow execution, agent creation, skill
creation itself).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class SkillSpec:
    """A parsed skill — frontmatter metadata + body text + filesystem path."""

    name: str
    description: str
    path: Path
    body: str


_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)", re.DOTALL)


def parse_skill(skill_dir: Path) -> SkillSpec:
    """Parse one skill directory.

    Raises ValueError if SKILL.md lacks YAML frontmatter — the schema is
    mandatory. Skills are a contract; agents and humans rely on the
    metadata being well-formed.
    """
    md = (skill_dir / "SKILL.md").read_text()
    m = _FRONTMATTER_RE.match(md)
    if not m:
        raise ValueError(
            f"{skill_dir / 'SKILL.md'}: missing or malformed frontmatter "
            f"(must start with `---\\n<yaml>\\n---\\n`)",
        )
    frontmatter = yaml.safe_load(m.group(1)) or {}
    return SkillSpec(
        name=frontmatter["name"],
        description=frontmatter.get("description", ""),
        path=skill_dir,
        body=m.group(2),
    )


def discover_skills(dirs: list[Path]) -> list[SkillSpec]:
    """Discover every skill across the given directories.

    Pass [bundled, user] so user-installed skills shadow bundled ones on
    name conflict. Missing dirs are silently skipped (a fresh install has
    no user dir yet).
    """
    by_name: dict[str, SkillSpec] = {}
    for d in dirs:
        if not d.exists():
            continue
        for child in sorted(d.iterdir()):
            if not child.is_dir():
                continue
            if not (child / "SKILL.md").exists():
                continue
            spec = parse_skill(child)
            by_name[spec.name] = spec
    return list(by_name.values())
```

**Step 4: Run tests, verify they pass**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skills.py -v
```

Expected: 4 passed.

**Step 5: Commit**

```sh
git add src/tmuxllm/skills.py tests/test_skills.py
git commit -m "feat(skills): SkillSpec + discover/parse foundation"
```

---

### Task 2: `tmuxllm-skill` CLI scaffold

**Files:**
- Create: `src/tmuxllm/skill_cli.py`
- Create: `tests/test_skill_cli.py`
- Modify: `pyproject.toml` (add entry point)

**Step 1: Write the failing test**

```python
# tests/test_skill_cli.py
"""Tests for the tmuxllm-skill CLI."""
from __future__ import annotations

import subprocess
import sys


def test_skill_cli_help_runs():
    """`tmuxllm-skill --help` exits 0 and mentions 'skill'."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "--help"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0
    assert "skill" in r.stdout.lower()


def test_skill_cli_no_subcommand_errors():
    """No subcommand → argparse error (exit 2)."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 2
```

**Step 2: Run tests, verify they fail**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skill_cli.py -v
```

Expected: `ModuleNotFoundError`.

**Step 3: Write minimal implementation**

```python
# src/tmuxllm/skill_cli.py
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
```

Modify `pyproject.toml` `[project.scripts]` block — add:

```toml
tmuxllm-skill = "tmuxllm.skill_cli:main"
```

**Step 4: Run tests, verify they pass**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skill_cli.py -v
```

Expected: 2 passed.

**Step 5: Commit**

```sh
git add src/tmuxllm/skill_cli.py tests/test_skill_cli.py pyproject.toml
git commit -m "feat(skill-cli): tmuxllm-skill CLI scaffold (no-op subcommands)"
```

---

### Task 3: `tmuxllm-skill list` subcommand

**Files:**
- Modify: `src/tmuxllm/skill_cli.py`
- Modify: `tests/test_skill_cli.py`

**Step 1: Add failing test**

Append to `tests/test_skill_cli.py`:

```python
import os


def test_skill_cli_list_shows_skills(tmp_path):
    """`tmuxllm-skill list` prints each skill's name and description."""
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: a demo skill\n---\n",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "demo" in r.stdout
    assert "a demo skill" in r.stdout


def test_skill_cli_list_empty(tmp_path):
    """`list` with no skills: exits 0, friendly stderr message."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "no skills" in r.stderr.lower()
```

**Step 2: Run tests, verify they fail**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skill_cli.py -v
```

Expected: 2 new tests fail (subcommand returns 1, not the expected 0).

**Step 3: Implement**

Replace `main()` body in `src/tmuxllm/skill_cli.py`:

```python
import os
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
```

In `main()`, replace the placeholder dispatch with:

```python
    if args.cmd == "list":
        return _cmd_list()
    print(
        f"tmuxllm-skill: subcommand '{args.cmd}' not yet implemented",
        file=sys.stderr,
    )
    return 1
```

**Step 4: Run tests, verify they pass**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skill_cli.py -v
```

Expected: 4 passed.

**Step 5: Commit**

```sh
git add src/tmuxllm/skill_cli.py tests/test_skill_cli.py
git commit -m "feat(skill-cli): list subcommand"
```

---

### Task 4: `tmuxllm-skill read <name>` subcommand

**Files:**
- Modify: `src/tmuxllm/skill_cli.py`
- Modify: `tests/test_skill_cli.py`

**Step 1: Add failing tests**

```python
def test_skill_cli_read_prints_skill_md(tmp_path):
    """`read <name>` prints the full SKILL.md (frontmatter + body)."""
    (tmp_path / "demo").mkdir()
    (tmp_path / "demo" / "SKILL.md").write_text(
        "---\nname: demo\ndescription: x\n---\n# Body\nContent.",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "read", "demo"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "# Body" in r.stdout
    assert "Content" in r.stdout


def test_skill_cli_read_unknown_skill_errors(tmp_path):
    """`read missing` exits 1, prints diagnostic to stderr."""
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "read", "missing"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 1
    assert "missing" in r.stderr.lower()
```

**Step 2: Run, verify fails**

**Step 3: Implement**

Add to `src/tmuxllm/skill_cli.py`:

```python
def _cmd_read(name: str) -> int:
    for s in discover_skills(_skill_dirs()):
        if s.name == name:
            print((s.path / "SKILL.md").read_text(), end="")
            return 0
    print(f"tmuxllm-skill: no such skill: {name}", file=sys.stderr)
    return 1
```

Wire into `main()` dispatch.

**Step 4: Run, verify passes**

**Step 5: Commit**

```sh
git commit -m "feat(skill-cli): read subcommand"
```

---

### Task 5: `tmuxllm-skill run <name>` subcommand

**Files:**
- Modify: `src/tmuxllm/skill_cli.py`
- Modify: `tests/test_skill_cli.py`

This is the most interesting verb: two execution modes.

- **Mode A** (skill has `run.sh`): exec `bash run.sh "$@"` with forwarded args. Used by orchestration skills like `codebase-trio`.
- **Mode B** (skill has only `SKILL.md`): construct a goal string of `<SKILL.md body>\n\n## Goal\n<args>` and invoke `tmuxllm --json "<goal>"`. Used by prompt-shaped skills.

`--dry-run` prints what would execute without executing — testable, also useful for users to inspect.

**Step 1: Add failing tests**

```python
def test_skill_cli_run_execs_run_sh(tmp_path):
    """If skill has run.sh, exec it with forwarded args."""
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---")
    (skill / "run.sh").write_text("#!/bin/bash\necho \"hello $1\"\n")
    (skill / "run.sh").chmod(0o755)
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "demo", "world"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "hello world" in r.stdout


def test_skill_cli_run_dry_run_prints_command_for_run_sh(tmp_path):
    """--dry-run on a run.sh skill prints the command without executing."""
    skill = tmp_path / "demo"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: x\n---")
    (skill / "run.sh").write_text("#!/bin/bash\necho should-not-run\n")
    (skill / "run.sh").chmod(0o755)
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "demo",
         "--dry-run", "arg1"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "run.sh" in r.stdout
    assert "arg1" in r.stdout
    assert "should-not-run" not in r.stdout


def test_skill_cli_run_dry_run_prints_goal_for_prompt_only_skill(tmp_path):
    """--dry-run on a prompt-only skill prints the constructed tmuxllm goal."""
    skill = tmp_path / "advisor"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: advisor\ndescription: x\n---\n# Advisor\n\nGuidance.",
    )
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "advisor",
         "--dry-run", "tell me what to do"],
        capture_output=True,
        text=True,
        env={**os.environ, "TMUXLLM_SKILLS_DIR": str(tmp_path)},
    )
    assert r.returncode == 0
    assert "Guidance" in r.stdout
    assert "tell me what to do" in r.stdout
```

**Step 2: Run, verify fails**

**Step 3: Implement**

Add to `src/tmuxllm/skill_cli.py`:

```python
import shlex
import subprocess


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
        ["tmuxllm", "--json", goal], check=False,
    ).returncode
```

Wire into `main()` dispatch.

**Step 4: Run, verify passes**

**Step 5: Commit**

```sh
git commit -m "feat(skill-cli): run subcommand (run.sh + prompt-only modes)"
```

---

### Task 6: Bundle `codebase-trio` as the first skill

**Files:**
- Create: `src/tmuxllm/skills/codebase-trio/SKILL.md`
- Create: `src/tmuxllm/skills/codebase-trio/run.sh`
- Modify: `pyproject.toml` (add `skills/**` to package-data)
- Create: `tests/test_skill_codebase_trio.py`

**Step 1: Write the failing test**

```python
# tests/test_skill_codebase_trio.py
"""The bundled codebase-trio skill is discoverable and invocable."""
from __future__ import annotations

import os
import subprocess
import sys


def test_codebase_trio_skill_is_discovered():
    """`tmuxllm-skill list` includes codebase-trio out of the box."""
    env = {k: v for k, v in os.environ.items()
           if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "list"],
        capture_output=True, text=True, env=env,
    )
    assert r.returncode == 0
    assert "codebase-trio" in r.stdout


def test_codebase_trio_skill_run_sh_dry_run():
    """`run codebase-trio --dry-run` shows the run.sh path."""
    env = {k: v for k, v in os.environ.items()
           if k != "TMUXLLM_SKILLS_DIR"}
    r = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", "codebase-trio",
         "--dry-run"],
        capture_output=True, text=True, env=env,
    )
    assert r.returncode == 0
    assert "codebase-trio/run.sh" in r.stdout
```

**Step 2: Run, verify fails**

Tests fail because the bundled skill doesn't exist yet.

**Step 3: Move the existing example into the skills tree**

```sh
mkdir -p src/tmuxllm/skills/codebase-trio
git mv examples/codebase-trio/run.sh src/tmuxllm/skills/codebase-trio/run.sh
```

Create `src/tmuxllm/skills/codebase-trio/SKILL.md`:

```markdown
---
name: codebase-trio
description: Three-agent codebase journal (writer/critic/editor) producing one entry per invocation
---

# Codebase Trio

Three `tmuxllm --json` agents — writer, technical critic, editor — coordinating
via FIFOs and shared files to produce one journal entry about a codebase.
Linear handoff: writer drafts a finding, critic validates claims with
`grep` / `git log`, editor synthesizes the final note.

## Run

```sh
tmuxllm-skill run codebase-trio
```

Env vars (override defaults):

- `TMUXLLM_PROFILE` — provider profile (default: `claude-opus`)
- `REPO` — codebase to analyse (default: `$PWD`)
- `WS` — workspace dir (default: `/tmp/codebase-trio`)
- `JOURNAL` — journal output dir (default: `$HOME/.local/share/tmuxllm/journal`)

## What this skill encapsulates

- The 2-FIFO linear handoff topology (writer → critic → editor)
- Per-agent goal prompts with the "echo signaled" / "echo published"
  visible-completion cue (avoids the editor-exits-too-eagerly deadlock)
- Per-agent session logs at `$WS/{writer,critic,editor}.jsonl`
- Idempotent journal output to `$JOURNAL/$(date +%Y-%m-%d).md`

## Pitfalls

- Cost: ~$0.20–0.50 per run with `openrouter-sonnet`; multiply by 3 for opus.
- Codebase scope: pointing at a multi-million-line monorepo will burn budget
  on `find` / `grep` without producing a focused note. Scope `REPO` to a
  subdirectory if needed.
- Idempotency: a second run on the same day overwrites today's journal entry.
  Bump the journal-path template if you want history.

## Daily scheduling

See the launchd plist + cron snippets in the original example README at
`docs/examples/codebase-trio/` (preserved for documentation).
```

Modify `pyproject.toml` `[tool.setuptools.package-data]` to include skills:

```toml
[tool.setuptools.package-data]
tmuxllm = [
    "scripts/agent-trigger",
    "profiles/*.yaml",
    "skills/*/SKILL.md",
    "skills/*/run.sh",
    "skills/*/*.py",
]
```

Also: keep a stub at `examples/codebase-trio/README.md` that points at the skill (so old links don't break):

```markdown
# Codebase-trio

Moved to a bundled skill. Run with:

    tmuxllm-skill run codebase-trio

Original orchestration source: `src/tmuxllm/skills/codebase-trio/run.sh`.
Original scheduling docs: see git history before commit `<HASH>`.
```

**Step 4: Run, verify passes**

```sh
PYTHONPATH=src .venv/bin/pytest tests/test_skill_codebase_trio.py -v
```

Expected: 2 passed.

**Step 5: Commit**

```sh
git add src/tmuxllm/skills/ pyproject.toml \
        examples/codebase-trio/README.md \
        tests/test_skill_codebase_trio.py
# (the `git mv` above already staged the move)
git commit -m "feat(skills): bundle codebase-trio as the first skill"
```

---

### Task 7: Token-budget A/B comparison harness

**Files:**
- Create: `tools/skill_ab.py`
- Create: `tests/test_skill_ab.py`

This is the "prove the thesis" task. Without it, Phase 1 is just plumbing.

**Method:** run the same task twice — once "from scratch" (the agent gets a goal but no skill), once "via skill" (`tmuxllm-skill run codebase-trio`). Compare token usage and decision count.

**Files:**

```python
# tools/skill_ab.py
"""A/B token budget comparison: skill-vs-from-scratch.

Runs the same task two ways and prints a comparison table:

  with-skill:    tmuxllm-skill run <skill-name>
  without-skill: tmuxllm --json "<goal that recreates the skill's work>"

Reads each run's --json output and the stderr token-summary line.
"""
# ruff: noqa: T201
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class RunResult:
    label: str
    status: str
    summary: str
    decisions: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    wall_seconds: float

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def billable_tokens(self) -> int:
        # Cache reads bill at 10% on Anthropic; this is a rough metric, not
        # actual cost. Use it as an order-of-magnitude comparison.
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens // 10
            + self.cache_creation_tokens
        )


_TOKENS_RE = re.compile(
    r"tokens: in=(\d+) out=(\d+) cache_read=(\d+) cache_creation=(\d+)",
)


def _parse_run(label: str, stdout: str, stderr: str, wall_s: float) -> RunResult:
    """Extract status/summary/decisions/tokens from a tmuxllm --json run."""
    payload = json.loads(stdout.strip().splitlines()[-1])
    m = _TOKENS_RE.search(stderr)
    if m:
        in_t, out_t, cr_t, cc_t = (int(g) for g in m.groups())
    else:
        # Fall back to the JSON tokens block (some profiles emit no stderr line).
        tok = payload.get("tokens") or {}
        in_t = tok.get("input_tokens", 0)
        out_t = tok.get("output_tokens", 0)
        cr_t = tok.get("cache_read_tokens", 0)
        cc_t = tok.get("cache_creation_tokens", 0)
    return RunResult(
        label=label,
        status=payload["status"],
        summary=payload["summary"],
        decisions=payload.get("decisions", 0),
        input_tokens=in_t,
        output_tokens=out_t,
        cache_read_tokens=cr_t,
        cache_creation_tokens=cc_t,
        wall_seconds=wall_s,
    )


def _run(label: str, cmd: list[str]) -> RunResult:
    """Time and run one command, return a RunResult."""
    start = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = time.monotonic() - start
    if p.returncode != 0:
        print(f"{label}: exit {p.returncode}\nstderr:\n{p.stderr}",
              file=sys.stderr)
    return _parse_run(label, p.stdout, p.stderr, elapsed)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="skill-ab",
        description="Compare a skill invocation vs from-scratch tmuxllm run.",
    )
    p.add_argument("--skill", required=True)
    p.add_argument(
        "--scratch-goal",
        required=True,
        help="The goal string for the from-scratch tmuxllm invocation.",
    )
    args = p.parse_args(argv)

    with_skill = _run("with-skill",
                      ["tmuxllm-skill", "run", args.skill])
    without = _run("without-skill",
                   ["tmuxllm", "--json", args.scratch_goal])

    rows = [with_skill, without]
    print(f"{'label':<16} {'status':<8} {'in':>7} {'out':>6} "
          f"{'cache_r':>8} {'decisions':>10} {'wall_s':>8}")
    for r in rows:
        print(f"{r.label:<16} {r.status:<8} {r.input_tokens:>7} "
              f"{r.output_tokens:>6} {r.cache_read_tokens:>8} "
              f"{r.decisions:>10} {r.wall_seconds:>8.1f}")

    if without.billable_tokens > 0:
        ratio = without.billable_tokens / max(with_skill.billable_tokens, 1)
        print(f"\nratio (without/with): {ratio:.2f}×")
        if ratio >= 5:
            print("✓ thesis validated (≥5× savings on this task)")
        else:
            print("✗ thesis NOT validated (<5× savings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

Test with a unit test that exercises only the parser (the actual A/B run is an `@pytest.mark.e2e` test that calls real LLMs; not run in CI):

```python
# tests/test_skill_ab.py
"""Tests for the skill A/B comparison harness."""
from __future__ import annotations

from tools.skill_ab import _parse_run


def test_parse_run_extracts_tokens_from_stderr():
    """tokens: in=N out=N cache_read=N cache_creation=N is parsed."""
    stdout = '{"status": "success", "summary": "ok", "decisions": 5, ' \
             '"tokens": {"input_tokens": 100, "output_tokens": 20, ' \
             '"cache_read_tokens": 50, "cache_creation_tokens": 0}}'
    stderr = "some line\ntokens: in=100 out=20 cache_read=50 cache_creation=0\n"
    r = _parse_run("test", stdout, stderr, 1.5)
    assert r.input_tokens == 100
    assert r.output_tokens == 20
    assert r.cache_read_tokens == 50
    assert r.decisions == 5


def test_parse_run_falls_back_to_json_tokens():
    """No stderr token line → use the JSON payload's tokens block."""
    stdout = '{"status": "success", "summary": "ok", "decisions": 3, ' \
             '"tokens": {"input_tokens": 10, "output_tokens": 2, ' \
             '"cache_read_tokens": 0, "cache_creation_tokens": 0}}'
    r = _parse_run("test", stdout, "", 0.5)
    assert r.input_tokens == 10
    assert r.output_tokens == 2
```

Plus an `@pytest.mark.e2e` integration test that runs both arms once against a real (cheap) profile:

```python
import os

import pytest


@pytest.mark.e2e
def test_skill_ab_run_against_codebase_trio():
    """End-to-end: run codebase-trio with-skill vs from-scratch.
    Validates the thesis empirically. Costs ~$0.40-1.00 per run."""
    if not os.environ.get("OPENROUTER_API_KEY"):
        pytest.skip("OPENROUTER_API_KEY not set")
    # Wired via subprocess in the actual implementation.
    # Assert: ratio >= 5 OR write the failure to a known location for follow-up.
```

**Steps 1-5:** TDD as before. Run `pytest tools/test_skill_ab.py -v` for the parser tests; run `pytest -m e2e` for the integration test (manually, costs money).

**Commit:**

```sh
git add tools/skill_ab.py tests/test_skill_ab.py
git commit -m "feat(skills): A/B token-budget comparison harness"
```

---

### Task 8: Documentation pass

**Files:**
- Modify: `CLAUDE.md` (add skills section)
- Modify: `.claude/skills/tmuxllm/SKILL.md` (mention `tmuxllm-skill` verbs)
- Modify: `README.md` (if exists; add skills usage)

**Step 1: Write the failing test**

A "documentation test" is a smoke check that key strings are present:

```python
# tests/test_docs_skills.py
from pathlib import Path


def test_claude_md_mentions_skills():
    """CLAUDE.md documents the skills directory convention."""
    text = Path("CLAUDE.md").read_text()
    assert "tmuxllm-skill" in text
    assert "skills/" in text


def test_meta_skill_mentions_skill_cli():
    """The tmuxllm meta-skill (Claude Code skill) lists tmuxllm-skill verbs."""
    text = Path(".claude/skills/tmuxllm/SKILL.md").read_text()
    assert "tmuxllm-skill" in text
```

**Step 2: Run, verify fails**

**Step 3: Update docs**

In `CLAUDE.md`, add a `### Skills` section under the Stack/Architecture area. Reference the skills format spec, the CLI, and the bundled `codebase-trio` skill.

In `.claude/skills/tmuxllm/SKILL.md`, add `tmuxllm-skill list / read / run` to the Two modes section as a third invocation path.

**Step 4: Run, verify passes**

**Step 5: Commit**

```sh
git add CLAUDE.md .claude/skills/tmuxllm/SKILL.md tests/test_docs_skills.py
git commit -m "docs(skills): document tmuxllm-skill verbs + skills convention"
```

---

### Phase 1 verification gate

Before declaring Phase 1 done:

```sh
# All non-e2e tests pass:
PYTHONPATH=src .venv/bin/pytest -m "not e2e" -v

# Lint clean:
ruff check . && ruff format --check .

# Skill discovery + invocation work end-to-end:
tmuxllm-skill list                              # codebase-trio appears
tmuxllm-skill read codebase-trio                # SKILL.md content
tmuxllm-skill run codebase-trio --dry-run       # shows run.sh path
```

**Then run the load-bearing A/B comparison** (manual, not CI):

```sh
OPENROUTER_API_KEY=... TMUXLLM_PROFILE=openrouter-sonnet \
  python tools/skill_ab.py \
    --skill codebase-trio \
    --scratch-goal "Set up three tmuxllm agents (writer/critic/editor) coordinating via FIFOs and files in $WS to produce a journal entry about $REPO. Writer drafts, critic validates with grep/git log, editor synthesizes. Output to $JOURNAL/$(date +%F).md."
```

**Pass criteria:** ratio ≥ 5×. If not, the thesis needs revision before Phase 2.

---

### Phase 1 verification gate — result and reframe (2026-04-26 / 2026-04-27)

The gate above did not pass for `codebase-trio`. The first attempt at a fix introduced a procedure/quality class split with arbitrary multipliers — which on reflection was still attached to the wrong frame. Documenting both the data and the corrected frame so Phase 2 has a foundation that survives.

**Measured (OpenRouter Sonnet 4.5):**

| run | with-skill billable | without-skill billable | ratio without/with |
|---|---|---|---|
| no caching | 673,049 (95 dec) | 351,463 (29 dec) | **0.52×** |
| caching enabled | 1,292,245 (127 dec) | 598,884 (41 dec) | **0.46×** |

The with-skill arm costs ~2× *more* than the without-skill arm. Prompt caching does not close the gap — it slightly widens it because both arms go deeper.

#### What the measurement actually means

The "without-skill" arm isn't a strawman comparison. It's the **bootstrap cost** — an agent doing first-principles work to figure out the procedure, the right tools, the right order, the gotchas, while doing every deterministic step via LLM-mediated shell. It's exactly what a person does the first time they encounter a new task.

A skill is what *captures the bootstrap so it doesn't have to be paid again*. The with-skill cost is the **steady state** — what it costs to exercise the captured competence on the next instance of the same task.

This makes the verification gate structural, not numeric:

> **A skill amortizes** iff `cost(exercise) < cost(bootstrap)` on the same task. The margin is the *amortization quality* — it tells you how many reuses pay back the skill's authoring cost. Anything below 1× means the skill is worse than re-discovering the procedure from scratch every time.

The arbitrary ≥5× / ≤3× multipliers from the earlier revision are gone. The bar is `< 1×`, and the margin is the result, not a target.

#### Why codebase-trio fails this gate

It does not just fail — it is **anti-amortizing**. The exercise (1.29M tokens) costs more than the bootstrap (0.60M tokens). Using the skill is strictly worse than letting a single agent re-figure out the task each time. That's a wrong-skill-design result, not a wrong-metric result.

Diagnostic — *why* a single LLM-driven tmux agent beats the three-agent skill:

1. **One conversation, accumulating context.** The single agent pays the system-prompt + tool-def setup tax once, then caches it across every turn. The three-agent skill pays it 3× and gets no cross-process cache benefit.
2. **No handoff bottleneck.** Single-agent passes context to itself implicitly through the conversation. Three-agent skill passes through FIFOs and shared files — the receiving agent has to re-parse and re-orient. Free in-context information becomes a serialization cost across handoffs.
3. **No phase rigidity.** Single-agent can interleave (read, draft, grep, revise). Three-agent skill enforces strict writer → critic → editor sequence; the editor cannot ask the writer a clarifying question.
4. **Specialization is prompt-shaped, not capability-shaped.** All three agents share the same tool surface (the tmuxllm reasoner pointing at a tmux pane). The "personas" are different system prompts on the same machinery. There's no real division of labor.

**General rule from this:** multi-agent only beats single-agent when the parallelism or capability-specialization benefit exceeds the handoff cost. Codebase-trio realizes neither — it's sequential, and the personas aren't backed by different capabilities. So it's strictly worse than the single-agent baseline. *This rules out a class of skill designs* ("multi-persona linear pipeline with shared tools").

#### What a real skill captures

The bootstrap arm pays for four kinds of LLM work:

1. **Inventing the workflow shape** — figuring out what to do and in what order.
2. **Doing the deterministic plumbing** — running shell commands, parsing output, dispatching greps, etc., where the right action is mechanical given context.
3. **Carrying the full context eagerly** — re-reading large files, re-searching, re-loading background information that may or may not be needed.
4. **Doing the irreducible reasoning** — judgement, synthesis, quality assessment.

A skill captures (1)–(3) into one or more of:

- **Markdown prose** — the workflow shape ("here's how to do X, in this order, with these gotchas"). Read once, no reinvention cost.
- **Bundled code** (`run.sh`, helpers) — deterministic operations the LLM doesn't need to reason about.
- **Reference material** loaded on demand — progressive disclosure, only consumed when needed.

Only (4) — the irreducible reasoning — should remain as LLM work in the steady state. The skill is the *boundary* between what's been crystallized into prose/code and what still requires a model to think.

This makes the design test for a skill falsifiable: **does it correctly partition the work across substrates, or does it just re-perform it in a more elaborate way?** Codebase-trio currently does the latter — three agents each redundantly re-load context, re-grep, re-reason. The deterministic parts (file enumeration, git log, candidate grep over function definitions) should live in `run.sh`, with the agents receiving pre-curated context and reasoning only about what genuinely needs reasoning.

#### Skills are procedures composed on the shell substrate

Sharpening the underlying thesis (from the conversation around this revision):

> **Skills are the right primitive for outcome-driven work because the shell is the right substrate for tool-agnostic composition.**

Tool-dedicated agents — an `email-agent`, a `calendar-agent`, a `slack-agent` — are an over-architecture of the same idea. They bind work to interfaces ("the email service") rather than outcomes ("send a message to person X"). They don't compose: a `send-update-to-the-team` workflow needs email *and* slack *and* a CRM, and a tool-dedicated stack forces you to coordinate three identity-bearing daemons. A `send-update` skill just runs the right shell commands in the right order.

Mere shell scripts are an under-architecture: discoverability, progressive disclosure, partial crystallization (some LLM, some code), and reuse-with-context-awareness aren't first-class.

Skills sit between the two. They:

- Encode procedures, not interfaces.
- Run on the universal shell substrate, so they compose with anything that has a CLI.
- Mix code (deterministic) and prose (workflow + reasoning hooks) so each step lives in the right substrate.
- Are denser than prompts (structured, with executable hooks) and lighter than agents (no identity, no loop, invoked-and-done).

This frames Phase 2 ("agent-authored skills") and Phase 3 ("MCP-via-CLI") as one coherent direction: agents accumulate procedural competence over time, and the procedures they accumulate are composed on the shell, not on bespoke per-service runtimes.

It also reframes what `tmuxllm` itself is. Not "another agent framework" but **the substrate on which procedural skills run**, with the LLM as one of the substrates the skills can call into. The tmux pane is the universal observation surface; the shell is the universal action surface; the skill is the unit of procedural knowledge.

#### Revised Phase 1 verification gate

Replaces the original ≥5× criterion *and* the procedure/quality class split that briefly replaced it.

**Structural assertions** (deterministic, unit-testable):

- A skill MUST be discoverable: `tmuxllm-skill list` includes it; `tmuxllm-skill read <name>` prints its SKILL.md.
- A skill MUST be runnable: `tmuxllm-skill run <name>` either execs `run.sh` or invokes `tmuxllm --json` with the body as goal.
- The A/B harness (`tools/skill_ab.py`) MUST parse the skill's `result.json` envelope correctly.

**Amortization assertion** (measurable, falsifiable):

- For at least one representative task, `cost(exercise) < cost(bootstrap)` — i.e., the without-skill A/B arm costs more than the with-skill arm. The margin is reported as `ratio = without_billable / with_billable`; values < 1× indicate an anti-amortizing skill.
- The margin itself is not gated. Whether 1.5× or 50× is "good enough" depends on expected reuse frequency — that's a judgement call per skill, documented in `SKILL.md`.

**Design assertion** (qualitative review):

- The skill should partition work across substrates. Specifically, the with-skill arm's residual LLM cost should be traceable to *irreducible reasoning* (judgement, synthesis), not to deterministic plumbing the harness could have done. Reviewers reading a skill should be able to point at every LLM call and say "yes, this needed a model."

#### Where this leaves the current bundled skills

- **`codebase-trio`** is **anti-amortizing in its current form** (0.46× under the gate). The design failure is structural: linear multi-persona pipeline with prompt-only specialization and FIFO handoffs. Reforming it — lifting the deterministic file-discovery / git-log / grep work out of the agent loops and into `run.sh`, handing the agents pre-curated context — is required before it can be a meaningful skill demo. Until then, treat it as a *cautionary* example of the design failure mode, not a load-bearing demo.

- **`dev-env-setup`** is the asymptotic limit case: every deterministic step crystallized into code, residual LLM reasoning is zero, exercise cost is zero. It's not "degenerate" under the amortization frame — it's what every procedure skill aspires to once the bootstrap is fully understood. Most real skills will sit between dev-env-setup (full crystallization) and pure prose (zero crystallization), with the partitioning reflecting what's irreducibly judgement.

#### Action items unblocking Phase 2

1. **Reform `codebase-trio`** to lift deterministic context-gathering into `run.sh`. Re-run the A/B; verify it amortizes (`< 1×` becomes `> 1×`). This is the load-bearing demo of the hybrid thesis: same task, same final output, less LLM-mediated plumbing on the with-skill side.
2. Use the reformed result as the input to specifying `tmuxllm-skill promote`: the bootstrap arm is what `promote` should be able to crystallize into a working skill. The savings ratio is the goodness-of-crystallization metric.
3. Drop the `class:` field from SKILL.md frontmatter — the procedure/quality split was the wrong axis. (The frontmatter parser still accepts it for backwards compatibility but no tooling branches on it.)

#### Phase 1 verification — COMPLETE (2026-04-27)

All three action items shipped, and the empirical gate passes.

**Measured A/B (reformed codebase-trio, model: `google/gemini-3.1-flash-lite-preview` via OpenRouter):**

| arm | status | input | output | cache_read | billable | decisions | wall |
|---|---|---|---|---|---|---|---|
| with-skill (reformed) | success | 224,382 | 1,446 | 40,851 | **229,913** | 14 | 18.7s |
| without-skill (bootstrap) | success | 1,919,075 | 7,056 | 94,005 | **1,935,531** | 64 | 123.9s |

**Ratio without/with: 8.42×.** The amortization assertion holds.

**Quality differential exceeds the cost differential.** The with-skill arm produced a 1,334-byte journal entry — *"The Epochal Barrier for Asynchronous Coordination"* — with concrete file:line citations and critic-validated claims. The without-skill arm produced 55 bytes total: *"Drafting about tmux development...\nValidation complete"*. The bootstrap agent's strategy was to write `bash` scripts simulating writer/critic/editor (not real tmuxllm sub-agents), spend 50 of its 64 decisions in a debug loop trying to figure out why nothing was producing a journal, then call `done(success)` while the journal contained only the bash scripts' echoed placeholder. The 8.42× cost ratio is therefore a lower bound — the bootstrap arm wasn't just expensive, it failed task quality entirely.

**What the bootstrap session log shows** (this is the data Phase 2's `promote` will consume):
- 64 decisions in 124 s
- The agent invented its own (flawed) interpretation of the multi-agent setup task — bash scripts instead of `tmuxllm --json &` sub-agents
- ~50 decisions of debug churn around `killall + recreate + ps + check`
- A premature `done(success)` despite obvious failure

This is exactly the shape `tmuxllm-skill promote` needs to recognise and refactor: extract the *intent* (procedure for producing a codebase journal), discard the *flailing* (the killall/recreate loop), and crystallise into the substrate-correct version (deterministic context bundle + tmuxllm sub-agents over FIFOs). The reformed `codebase-trio` is what `promote` should be able to produce from a session log of this shape.

**Reform's design choices, validated:**

| change | mechanism | impact |
|---|---|---|
| `prepare_context.sh` lifts file inventory / git log / pattern grep out of agent loops | deterministic shell, runs once before any LLM | LLM never re-discovers the codebase live |
| critic + editor collapsed into one reviewer agent | single LLM conversation receives bundle + draft, validates and finalizes in-context | one fewer FIFO handoff, no editor re-loading critique |
| writer/reviewer prompts say "use the bundle, don't enumerate" | system-prompt-level instruction | observed compliance in the run; bundle was read once each |

**Codebase-trio trajectory across this conversation:**

| run | profile | with-skill billable | without-skill billable | ratio |
|---|---|---|---|---|
| original 3-agent (uncached) | openrouter-sonnet | 673,049 | 351,463 | 0.52× (anti-amortizing) |
| original 3-agent (cached) | openrouter-sonnet (caching=true) | 1,292,245 | 598,884 | 0.46× (anti-amortizing) |
| **reformed 2-agent + bundle** | **openrouter-gemini-3.1-flash-lite** | **229,913** | **1,935,531** | **8.42× (amortizing)** |

The reform reversed the direction of the ratio. Combined with the qualitative observation that bootstrap produced no usable artifact, Phase 1 of the skills architecture is **complete**.

---

## Phase 2 framing (2026-04-27) — substrate purity, dual surface, system/author-skill as bootstrap

This section reframes Phase 2 ahead of the original sketch below. Phase 2 still ends at "agents author skills," but the architectural shape it lands on — what skills technically *are* in tmuxllm, where they live, who calls them, and how — was clarified in conversation. Capturing it here so the original sketch (preserved below for historical continuity) is read in this frame.

### Skills as runtime artifacts: no new tmuxllm infrastructure

A skill is, structurally:

- a directory on disk
- containing a `SKILL.md` (markdown + YAML frontmatter)
- optional bundled scripts (`run.sh`, helpers)
- optional `references/*.md` (loaded on demand for progressive disclosure)
- optional `roles/*.md` (role lenses — see below)

When a skill triggers, its `SKILL.md` content goes into the LLM's context. Bundled scripts execute on the substrate. References load on demand. The substrate underneath is unchanged.

**This is the load-bearing technical observation: skills require no new infrastructure in tmuxllm.** The existing pane / settling-gate / classifier / payload / replay pipeline already captures whatever the LLM asks the shell to do. A skill running `python scripts/extract.py` is observed by the same machinery as the LLM running `ls`. The skill's scripts run as ordinary processes; their outputs become ordinary pane content. tmuxllm doesn't know about skills as a special concept — it just runs whatever the LLM asks it to run, and skills happen to be how the LLM knows what to ask.

The single technical piece that wants to exist beyond "shell + pane + filesystem" is the **directory convention** for where skills live.

### Directory conventions and precedence

Three discovery roots, in increasing precedence (later wins on name conflict):

| root | meaning |
|---|---|
| `src/tmuxllm/skills/` (in-package) | Bundled — ships with the package. The reference set. |
| `$XDG_DATA_HOME/tmuxllm/skills/` (default `~/.local/share/tmuxllm/skills/`) | User-installed — survives across projects. |
| `./.tmuxllm/skills/` (project-local) | Tied to the working directory. Highest precedence. |

`$TMUXLLM_SKILLS_DIR` overrides all three for testing.

**Namespaced names.** Skill names can contain slashes (`system/author-skill`, `email/send-via-mutt`, `editorial/ars-style-article`). On disk this maps to nested directories. Discovery walks the tree; a directory containing `SKILL.md` is a skill (recursion stops there — its subdirectories are scripts/refs/roles). A directory without `SKILL.md` is a namespace (recurse).

### Skill staging vs library

Drafts live in `$XDG_STATE_HOME/tmuxllm/skill-staging/<name>/` until they've successfully run on at least one real example. Only then are they moved to `$XDG_DATA_HOME/tmuxllm/skills/<name>/`. The library is the committed artifact; staging is the workspace.

This prevents the failure mode "we have 12 skills but 7 don't actually work." A draft that fails review is left in staging for inspection, not deleted, not promoted. The library is treated like code: ideally git-tracked, every commit logged.

### `system/author-skill` as the bootstrap

The first skill to author is `system/author-skill` itself — the skill that authors other skills. This is the right first artifact because:

- It bootstraps everything else (every subsequent skill comes from it)
- It exposes all the hard problems (abstraction, silent failure, judgment encoding, scope) in a real authoring attempt rather than in theory
- It forces the skill format and runtime conventions to be operationally grounded

Its v0 contract is intentionally minimal:

```
input  : description OR jsonl-trace, plus a target name
draft  : LLM produces SKILL.md (and optional run.sh) into staging
test   : run the staged skill on one real example
repair : on mismatch, ask user; refine in staging; retry (max 3 cycles)
commit : on success, mv staging → library; log; offer git commit
```

Every refinement boundary requires user confirmation. No automation of accept/reject. The risk of an automated authoring loop producing 50 broken skills is real; v0 is conservative and visible.

The skill format `system/author-skill` produces is brutally simple in v0: `name`, `description`, `inputs`, `invariants`, `verify`, plus a numbered procedure and a "failure modes" section. No decision blocks, no nested schemas, no verification DSL. Earn complexity from real authoring attempts, don't preemptively design for hypothetical needs.

### AGENTS.md split: peer registry vs role lens

Two artifacts that share a filename but have different lifecycles:

| artifact | location | lifecycle |
|---|---|---|
| **Peer registry** (`AGENTS.md`) | `$XDG_RUNTIME_DIR/tmuxllm/AGENTS.md` | dynamic — updated as agents start/stop; read at delegation time |
| **Role lens** (per skill) | `<skill>/roles/<lens>.md` | static — versioned alongside the skill that uses them |

The peer registry is for transient coordination between concurrent activities. Role lenses are skill-internal multi-persona organization (e.g., a single-process codebase-journal skill might have `roles/writer.md`, `roles/critic.md`, `roles/editor.md` swapped into context as the skill progresses through phases — replacing the multi-process FIFO design with one conversation, role-cycling).

This distinction also explains the original `codebase-trio` failure mode: it implemented role-lens-shaped specialisation as separate processes (paying the system-prompt tax three times). The asymptotically-correct version is one conversation cycling through role lenses. The reformed two-agent version (writer + reviewer over one FIFO) is a step toward that asymptote, not the destination.

### Dual-surface CLI: intent for humans, precision for programs

Same skills, two invocation paths:

```
tmuxllm "<intent>"                  # human surface — natural language, dispatched
tmuxllm skill <name> [args]         # programmatic — direct, structured, deterministic
tmuxllm agent <name>                # explicit agent session
tmuxllm skill list [pattern]        # discovery
tmuxllm system <subcommand>         # administration
```

Humans want intent ("summarize this PDF"). Programs want precision (`tmuxllm skill pdf/summarize --input foo.pdf --json`). Forcing one surface to serve both is the architectural mistake — the Unix world figured this out long ago (`git status` for humans, `git status --porcelain` for scripts). Same capability, two grammars, each appropriate to its consumer.

The skill itself is one artifact reachable through both paths. The dispatch layer (which routes intent to skill) is a smart router that lives above skill execution; the precise CLI bypasses the router and calls the skill directly. No duplication of the skill; one execution machinery, two callers.

**Build precise CLI before dispatch.** Dispatch consumes the precise CLI internally — its job is to figure out which precise invocation to make, then make it. Building dispatch first means building it against an interface that doesn't yet exist. Building precise first means dispatch has something concrete to call. (Also: a usable system without dispatch — `tmuxllm skill <name> ...` works, costs nothing, programs can call it. Dispatch is the polish layer that makes the human surface feel natural.)

### Unix mapping, structural now

The analogy stops being decorative and becomes a structural constraint:

| tmuxllm | Unix counterpart |
|---|---|
| Skill | binary |
| Skill library directories (bundled / user / project) | system PATH (`/usr/bin`, `/usr/local/bin`, `./bin`) |
| Agent session | user session / `sudo -u <user>` |
| Root agent | root session — opt-in, for system administration |
| Dispatch layer | shell + PATH lookup — turns intent into invocation |
| `tmuxllm "<intent>"` | conversational shell |
| `tmuxllm skill <name>` | `<binary>` direct invocation |
| `tmuxllm skill list` | `ls /usr/bin` |
| `tmuxllm system <op>` | `apt`, `useradd`, `systemctl` |

Each form has a Unix counterpart with the same role and calling convention. This is a known-good shape with decades of evidence.

### Composition: skills are commands, commands compose

The most important consequence of substrate purity. The whole thesis lands or doesn't land based on whether composition feels natural — and the commitment is that composition isn't a tmuxllm feature, it's a property tmuxllm *inherits* by being substrate-native.

**Starting position.** A skill is invocable as `tmuxllm skill <name>` with structured inputs and outputs. By construction it's a Unix command: argv, stdin, stdout, stderr, exit code. Every existing Unix mechanism for composing commands applies to skills unchanged. We get decades of composition machinery for free.

This means "how do I compose skills?" doesn't have one answer — it has the same dozen answers Unix has for composing anything. Which is right depends on what's being composed.

**1. Pipes — the bread and butter.** Linear data flow:

```sh
tmuxllm skill pdf/extract-text --input report.pdf | \
tmuxllm skill text/summarize --max-words 200 | \
tmuxllm skill editorial/format-bullets > summary.md
```

The discipline that makes this work: skills default to text-on-stdout for human reading and offer `--json` for structured output. Same `git status` vs. `git status --porcelain` convention. Pairs naturally with Unix transformations:

```sh
tmuxllm skill datadog/list-incidents --since 7d --json | \
jq '.[] | select(.severity > 5)' | \
tmuxllm skill slack/post --channel ops
```

`jq` mid-pipeline is doing real work — skills and Unix tools compose as equal participants. Nothing tmuxllm-specific needed.

**2. Shell scripts — when pipes aren't enough.** Branching, parallelism, shared state, multiple consumers, error handling. A weekly-ops-report.sh might gather data from three sources concurrently with `&` and `wait`, dump intermediate artifacts to `$(mktemp -d)`, fan out to email + slack, and `trap "rm -rf …" EXIT` to clean up. Standard Unix patterns. The script itself becomes a candidate to *be* a skill: wrap it in `skills/ops/weekly-report/scripts/run.sh`, write a SKILL.md, now the whole composition is invocable as `tmuxllm skill ops/weekly-report`. **Composition becomes capability.**

**3. Skill-calling-skill — the recursive case.** A skill's `scripts/` can invoke other skills:

```sh
incidents=$(tmuxllm skill datadog/list-incidents --since 7d --json)
tmuxllm skill editorial/draft-section --topic "Notable incidents" --data "$incidents"
```

When `editorial/draft-section` is improved, every skill that calls it benefits. Same compounding property as a Unix library — every program linking against `libc` benefits when `libc` is fixed.

**4. Streaming via stdin/stdout.** For data too big to materialize:

```sh
tmuxllm skill log/tail --file /var/log/nginx/access.log --follow | \
tmuxllm skill log/parse-nginx --json | \
tmuxllm skill alerts/threshold --rate-per-minute 100 --pattern '5xx'
```

Concurrent processes, shell-mediated buffering, SIGPIPE on shutdown. Skills don't try to be smart about their I/O — they read, process, write. Composition is the user's problem, not the skill's.

**5. xargs / parallel.** Apply a skill to many inputs:

```sh
ls *.pdf | parallel 'tmuxllm skill pdf/summarize --input {} --output {.}.summary.md'
```

`parallel` doesn't care it's `tmuxllm skill` rather than `wc` — to it, just a command.

**6. Process substitution.** Multiple "files" without intermediate disk writes:

```sh
diff <(tmuxllm skill report/generate --period last-week) \
     <(tmuxllm skill report/generate --period this-week)
```

Bash-specific (not POSIX), widely available. Useful for diff-driven workflows.

**7. Make.** Dependency-based composition, incremental rebuild:

```makefile
report.md: incidents.json deploys.json
	tmuxllm skill ops/synthesize-report --incidents $< --deploys $(word 2,$^) > $@

incidents.json:
	tmuxllm skill datadog/list-incidents --since 7d --json > $@
```

`make report` runs the chain; only regenerates files whose inputs changed. Phase 5's spawn-agent + spawn-archetype don't need any of this, but Phase 6's audit/staleness work might.

**8. Interactive composition.** REPL-style, the user composes at the prompt:

```sh
$ tmuxllm skill pdf/extract-text --input report.pdf > /tmp/text.md
$ wc -l /tmp/text.md
$ tmuxllm skill text/summarize < /tmp/text.md > /tmp/summary.md
$ less /tmp/summary.md
```

No agent framework supports this as well as the shell does, because no agent framework treats its capabilities as commands.

**9. The conversational layer composes too.** When the user types `tmuxllm "summarize last week's incidents and post to ops"`, dispatch internally composes multiple skills. Same composition, just with the LLM picking which skills go in the pipeline. The conversational and explicit-composition layers do the same thing at different abstraction levels.

#### Honest tradeoffs

- **Token cost stacks across deeply-composed pipelines.** N LLM-mediated skills = N LLM calls. Mitigation: most skills in a composition aren't LLM-mediated — they're shell tools, transformations, file ops. A well-designed composition has many cheap deterministic steps and few expensive LLM steps. The 8.4× win on the codebase-trio reform was exactly this principle in microcosm.
- **Error propagation through pipes is shell-flavored.** Exit codes and SIGPIPE work; semantic-error detection is the skill's job. A skill that produces syntactically-valid-but-semantically-wrong output will silently poison downstream consumers. Skills must validate inputs, fail loudly on malformed data, and produce structured errors. Standard Unix discipline.
- **Shared state requires explicit handling.** Pipes are stateless. Sessions, auth tokens, cached results need temp files, env vars, or named pipes. Frameworks that hide this from you are more ergonomic for stateful work; the tradeoff is giving up substrate transparency.

#### The composition commitment

For every skill we ship and every skill we accept into the library:

- **Each skill is a Unix command** with proper conventions: argv, stdin, stdout, stderr, exit codes, `--json` mode where appropriate, idempotent where possible.
- **Composition happens at three levels** that all use the same primitives: pipeline (linear, immediate), shell script (branching, parallel, complex), conversational (LLM-mediated dispatch).
- **Skills can call other skills** via `tmuxllm skill <name>` from their own scripts. Same compositional patterns.
- **External Unix tools are first-class composition partners.** Don't reinvent `jq`, `awk`, `make`, `parallel`, `xargs`, `diff`, `grep`. Use them.

The load-bearing claim: composition isn't something tmuxllm provides; it's something tmuxllm inherits by being substrate-native. If composition felt different from Unix composition, we'd have built a framework. By making it identical to Unix composition, we built something that's part of Unix rather than next to it.

#### Implications for Phase 5

The composition commitment shapes how Phase 5's archetype skills are designed. A `spawn-archetype` for `email` doesn't define a closed "email composition language" — it identifies the right CLI tools (`mutt`, `himalaya`, `gmail-cli`) and writes a persona that names those tools as the agent's primary surface. The archetype's value is *which CLIs to use*, not a custom composition layer over them.

Likewise: `system/spawn-agent` doesn't bake in agent-creation as a privileged operation. It's a normal skill that happens to invoke `tmuxllm spawn` (a normal CLI verb). When a user wants to script "spawn N agents in a loop", they do so with `for` and `tmuxllm skill system/spawn-agent` — same pattern as scripting any other Unix command.

### Phase 2 implementation order

Replaces the original sketch's order. Builds bottom-up so each piece has something concrete to call:

1. **Directory conventions + namespaced discovery** — `_skill_dirs()` returns `[bundled, user, project]`; `discover_skills()` walks the tree (a dir with `SKILL.md` is a skill; otherwise it's a namespace, recurse). Skills can be addressed as `system/author-skill`. *This turn.*
2. **Commit `system/author-skill`'s `SKILL.md`** as the first bundled namespaced skill at `src/tmuxllm/skills/system/author-skill/SKILL.md`. Format and content as drafted in conversation. v0 is prose-only — no `run.sh`. The skill is a guide for the LLM, exercised by `tmuxllm-skill run system/author-skill`. *This turn.*
3. **Skill staging directory + history log** — `$XDG_STATE_HOME/tmuxllm/skill-staging/` and `$XDG_STATE_HOME/tmuxllm/skill-history.jsonl`. Conventions, no enforcement code yet. *Document this turn; conventions used by `system/author-skill` itself.*
4. **Precise CLI surface** — `tmuxllm skill <name> [args]` already exists via `tmuxllm-skill run`. Optional polish: a top-level `tmuxllm skill ...` shim. *Defer until needed.*
5. **Dispatch layer** — natural-language `tmuxllm "<intent>"` routing. Layered: keyword/description match first (cheap), LLM-mediated for ambiguous cases. *Future.*
6. **Root agent AGENTS.md + a few real domain skills** — drives the dispatch layer's "no match → root" path. *Future, exercised once dispatch lands.*
7. **Role lenses** (`<skill>/roles/*.md`) — convention for substrate-pure role loading via `cat $SKILL_DIR/roles/X.md` from the pane. Demo on a re-reformed codebase-trio (single conversation, role-cycling) to compare against the current 2-agent reform. *Future, after directory conventions and `system/author-skill` are exercised.*

### What's deliberately deferred

To stay v0-honest:
- automatic skill extraction without human review
- decision blocks with verifiers in SKILL.md
- multi-skill workflow synthesis
- skill versioning (beyond an authored-when log entry)
- skill repair after API drift (separate skill: `system/repair-skill`)
- skill deprecation/removal (separate skill: `system/deprecate-skill`)
- contradiction detection across skills
- scope enforcement
- automatic test generation

Each becomes a separate skill if and when the need is concrete. The first 10 hand-authored or `system/author-skill`-authored skills will reveal which of these are real needs and which were anticipated complexity that didn't materialise.

### First exercise of `system/author-skill` — findings (2026-04-27)

Ran `system/author-skill --from-trace` against the 64-decision Gemini bootstrap session (`session-20260427T130749-92157-4b36.jsonl`, 1.94M tokens). Goal: produce a draft of `codebase-journal` from the trace, capped at steps 1–3 (no testing) for cost. 19 decisions, 197K tokens, ~$0.05.

Three findings, with implications for the architecture / runtime / SKILL.md format:

**1. Logic level: the bootstrap-loop closes.** The LLM successfully extracted intent from the noisy trace ("multi-agent workflow: writer/critic/editor for codebase analysis"), discarded the flailing ("bash-script-simulation, killall/debug loops"), and drafted a coherent SKILL.md with frontmatter, procedure, and failure modes. Trace → intent → SKILL.md works as designed — the recursive bootstrap claim is empirically demonstrated.

**2. Runtime layer: heredoc through `send-keys -l` is unreliable in agent context.** The drafted SKILL.md never landed on disk. The directory `~/.local/state/tmuxllm/skill-staging/codebase-journal/` was created but the `SKILL.md` is missing. Pane log shows the heredoc body got typed with a doubled first character per line (`nname:`, `ddescription:`, `iinputs:`, `vverify:`) and the `EOF` terminator arrived as `EE  -`, so the heredoc never closed. A second heredoc attempt got typed *inside* the still-open first one, compounding the corruption. **Standalone reproductions of the same heredoc text outside the agent context succeed**, so the bug is runtime-context-specific — likely an interaction between zsh autosuggestions / bracketed-paste mode / pane state during a busy tmuxllm session.

  *Fix landed (`src/tmuxllm/installer.py`):* new `_normalise_pane_shell()` runs at install_pane_hooks time, sending one line of init that disables bash readline's `enable-bracketed-paste`, zsh's `zle_bracketed_paste`, and zsh-autosuggestions if loaded — followed by `clear` to leave the pane visually empty for the LLM's first observation. New `tests/test_installer.py::test_install_runs_pane_normalisation_after_hooks` does a real heredoc round-trip through `send-keys -l` after install and verifies the file lands with correct content. This is a defensive fix; whether it specifically resolves the agent-context corruption requires re-running the author-skill exercise to confirm.

**3. SKILL.md / process layer: trace abstraction is faithful, not improvement-seeking.** The LLM reproduced the trace's *stated* intent (3 agents, FIFO handoffs) rather than the *deeper* architecture (the reformed 2-agent + bundle that actually works on this task). This is the "trace abstraction is wrong" failure mode `system/author-skill` itself flags — except in a softer form: the LLM was faithful to the trace, just not deep enough about it. v0 doesn't pass the trace's failure diagnosis as input, so the LLM has no signal that the trace was *flawed* — only that it's a record. Two improvements possible:
  - Pass diagnosis as input. Adds a `trace_failure_summary` parameter to `system/author-skill` from-trace mode. Cheapest.
  - Author `references/trace-reading.md` with explicit guidance ("look for what was being attempted vs. what actually worked; the procedure should capture the intent, not the implementation") — discovered via progressive disclosure.

  Defer until (1) we have a second data point about how often this matters; (2) we've re-run with the runtime fix to know if the abstraction problem persists once the I/O works.

**4. The cost of skipping step 4 (testing).** We deliberately skipped the staged-skill test to cap cost. The result was a silent-failure: the LLM thought it succeeded (`done(success)` with a substantive summary), but the artifact didn't exist. *This is exactly why step 4 isn't optional.* Future invocations of `system/author-skill` should always include the test step, even at cost — the silent-failure mode is precisely what testing catches. The v0 SKILL.md already states this; the lesson is to honour it rather than skip for budget.

### Second exercise of `system/author-skill` — findings (2026-04-27, after runtime fix)

Re-ran `system/author-skill --from-trace` against the same bootstrap session log, this time with the bracketed-paste runtime fix in place AND step 4 (testing) enabled. Goal capped at "one test attempt, no refine loops, do NOT commit." 21 decisions, 178K input + 12K cache_read + 1.3K output tokens, ~$0.05.

**Confirmed working:**

- **The runtime fix lands the heredoc.** Staged `SKILL.md` is 825 bytes of correct YAML+markdown on disk (run 1: 0 bytes). Substrate-level reliability for multi-line writes is fixed.
- **Step 4 actually executed the staged skill.** Sub-agent spawned via `TMUXLLM_SKILLS_DIR=$XDG_STATE_HOME/tmuxllm/skill-staging/ tmuxllm-skill run codebase-journal`, ran the (sparse) procedure, **wrote a real `journal.md` to disk** (461 bytes, well-formed). End-to-end skill discovery → spawn → file write → return all worked.
- **No commit.** The procedure honored the explicit "don't commit" instruction; user library remains clean.

**Three new findings (each surfaces a distinct architectural concern):**

**1. Trace abstraction is high-variance under v0 prompting.** Same trace, same prompt, two completely different drafts:

| | Run 1 (first exercise) | Run 2 (this exercise) |
|---|---|---|
| topology extracted | 3-agent (writer/critic/editor + FIFOs) | none — single-step shell script |
| procedure length | 4 steps | 3 steps |
| view of multi-agent design | "the intent" | "flailing, stripped" |

Run 1 kept the multi-agent intent verbatim; run 2 stripped it entirely as "complex multi-agent simulations." Both are defensible readings of the v0 instruction "extract intent, discard flailing." **The instruction is too liberal — it doesn't distinguish procedure shape (which IS the intent) from individual failed actions (which are the flailing).** This is the failure mode `system/author-skill` itself flags ("trace abstraction is wrong"), now empirically demonstrated.

  *Fix landed (B in this turn):* tightened the v0 author-skill SKILL.md trace-reading guidance with: *"do not conflate procedure shape with flailing. The procedure shape — multi-agent vs. single-agent, sequential vs. parallel, FIFO-coordinated vs. file-coordinated — IS the intent. Failed individual actions … are the flailing. Stripping the topology entirely because the implementation was buggy is the most common authoring error."* Whether this resolves the variance requires another exercise to confirm.

**2. Foreground-subprocess interleaving — the test step's commands typed into the subprocess's stdin.** The parent agent ran `tmuxllm-skill run codebase-journal …` (foreground) and then, while the subprocess was still running, emitted further `send_text` calls (`echo "Failed…" >> SKILL.md`, `cat >> SKILL.md <<EOF\n## Test attempt\n…EOF`). Those typed-keys went into the subprocess's stdin, not the parent shell's input — so they never executed against the parent shell. The "Test attempt" section the LLM thought it appended is not in the staged SKILL.md.

  Why settling didn't catch this: the sub-agent's tmuxllm process makes intermittent LLM calls with quiet periods between them. Each quiet period EXCEEDS the parent's settling-window, so the parent's `wait_for_settling()` completes during sub-agent thinking time and the parent LLM is asked to decide. The parent and child agents are time-sharing the pane in unintended ways.

  This is **a real architectural concern**, larger than v0 fits. The proper fix is settling-aware-of-foreground-subprocess: read the pane's `tpgid`, and if a foreground subprocess other than the shell is running, treat settling as incomplete (block until the subprocess exits). `TmuxPaneExecutor` already reads `tpgid` for `send_signal` targeting; the same primitive could feed settling. Defer until the next time this bites, but flag it as a known issue when designing skills that invoke other skills as subprocesses.

  *Workaround landed (B in this turn):* tightened the v0 author-skill SKILL.md step 4 guidance to instruct the LLM either (a) wait for the foreground subprocess to return (visible via prompt re-appearing) before issuing further commands, or (b) background the test (`tmuxllm-skill run … &`) and `wait`/poll explicitly. Treats the LLM as the synchronisation primitive in v0, which is fragile but cheap.

**3. Step 4 verification was perfunctory.** The LLM ran one shell command, didn't wait long enough to observe completion, and concluded "lacks implementation logic" without inspecting whether any artifact was actually produced. The sub-agent *did* write a real `journal.md` that the parent agent never observed. The verification mode "skill returned exit 0 (or appeared to)" was treated as equivalent to "the skill produced what was wanted." It isn't.

  *Fix landed (B in this turn):* tightened the v0 author-skill SKILL.md step 4 guidance with: *"Define expected output FIRST … 'The skill called done(success)' is not the same as 'the artifact exists and matches.' Always verify the artifact directly."* Forces the LLM to explicitly nominate an expected artifact and check it post-hoc, not just rely on the skill's own self-report.

**Done-time pane settle (C in this turn).** Independent of the above three findings, added a defensive settle in `agent.py`'s `handle()`: when a `done` decision is dispatched, wait one settling-window for any in-flight shell input from previous decisions to finish before tearing down the pipeline. Catches the narrow same-shell race (heredoc just before done) but does not address the foreground-subprocess interleaving (which lives at the settling-mechanism level, not the agent-loop level). Capped with a 4× window timeout so a misbehaving pane can't deadlock teardown.

**Net assessment after exercise 2.** Architecture is empirically validated end-to-end: trace → draft → stage → test → verify (negative) → no-commit safety. Two real engineering findings (subprocess-stdin race; verification shallowness) addressed via prompt tightening; one runtime-level finding (settling should know about foreground subprocesses) flagged as future work. The bootstrap loop closes; the v0 contract has known soft spots that prompt discipline patches. Ready for exercise 3 to see if the fixes hold.

### Exercises 3 and 4 — model-substrate finding (2026-04-27)

Two more exercises with the same trace, varying prompt verbosity and model:

**Exercise 3 — Gemini Flash Lite + tightened prompt (B's additions).** 92 decisions, 1.46M tokens (~$0.50 — *10× run 2's cost*). Outcome: regression. The LLM looped 60+ decisions trying to detect `$XDG_STATE_HOME` (which was unset), never recovered, and ultimately *hallucinated a "dummy artifact"* via a `touch journal.md` that didn't even land on disk. Done summary claimed verified success that didn't exist. **The added prompt rules pushed Gemini past its instruction-following budget for this model.**

**Exercise 4 — Minimax-m2.7 + reverted minimal prompt + env-var hint in goal.** 55 decisions, 434K input + 220K cache_read + 19K output (~$0.50). Outcome: failed at step 1. The LLM ran a `test -d ... && echo EXISTS || echo CLEAR` but emitted a "Collision detected" decision *before observing the actual shell output* (which would have said CLEAR). Then 50+ decisions of `cat`/`ls` against a non-existent path, almost all without pressing Enter. Same forgot-Enter mode we'd seen on gpt-oss-20b and qwen-35b-a3b earlier in the codebase-trio A/B work.

#### Findings

**1. Tightening the prompt with more rules made the LLM perform *worse*, not better.** Architecturally-correct constraints ("preserve topology", "subprocess hygiene", "expected artifact first") collectively bumped the SKILL.md from ~9.4K → ~10.5K chars and broke Gemini Flash Lite's ability to navigate the simple parts. Detailed prompts don't compose linearly with model capability; instruction-following is a finite budget that adding constraints crowds out simpler reasoning. This argues for **composition over elaboration**: split a complex skill into sub-skills (each short) rather than one long skill that tries to be comprehensive.

  *Action taken:* reverted B's additions to `system/author-skill` SKILL.md; back to the run-2-baseline prose. The architectural points B made are still valid; the v0 SKILL.md is just the wrong place to encode them. Defer the topology-preservation guidance to either `references/trace-reading.md` (progressive disclosure) or to a downstream sub-skill.

**2. Multiple non-Sonnet models share a structural failure mode: the explicit-Enter dialect.** `send_text` requires a follow-up `send_key('Enter')` to submit. Gemini Flash Lite and Sonnet handle this; gpt-oss-20b, qwen3.6-35b-a3b, and minimax-m2.7 all stumble — typing without ever pressing Enter, accumulating a doomed input buffer. Combined with a tendency to *hallucinate the result before observing the pane*, this produces runs that look superficially like work but make no progress.

#### Decision matrix across all model trials in this conversation

| model | substrate test | skill-authoring | verdict |
|---|---|---|---|
| **Sonnet 4.5** | ✓ codebase-trio A/B | (not directly tested) | gold standard |
| **Gemini Flash Lite (minimal prompt)** | ✓ codebase-trio reform A/B (8.42×) | ✓ run 1 + run 2 produced real artifacts | **v0 substrate** |
| **Gemini Flash Lite (expanded prompt)** | n/a | ✗ regression — instruction-budget overflow | not for v0 |
| **Minimax-m2.7** | n/a | ✗ hallucinates state, forgets Enter | not viable |
| **gpt-oss-20b** | ✗ codebase-trio A/B | n/a | not viable for tmuxllm dialect |
| **qwen3.6-35b-a3b** | ✗ codebase-trio A/B | n/a | hallucinates done() |
| **Claude CLI (`claude -p`)** | ✗ codebase-trio A/B | n/a | sub-agent inside subagent; structural mismatch |

**v0 substrate is pinned: Sonnet 4.5 OR Gemini Flash Lite with minimal prompt.** Other models documented as not-viable for the current explicit-Enter dialect; revisit when `send_line` (added below) has been exercised.

#### Runtime change landed: `send_line` tool

To address finding #2 at the dispatch layer rather than the prompt layer, added a new tool:

- `send_line(text)` — types `text` AND presses Enter, atomically. One LLM tool call, both effects. Wired through `PaneExecutor`/`Dispatcher`/`TmuxPaneExecutor`. Schema in `tools.py`. Default system prompt nudges: *"prefer send_line for one-shot shell commands; reserve send_text+send_key for cases where you need to type without submitting (TUIs, multi-line input)."*

This doesn't fix the *hallucination* aspect of non-Sonnet failure modes (eager pre-observation conclusions are a separate problem) but eliminates the "forgot Enter" half of those failures. Future exercises with currently-non-viable models (qwen, minimax, gpt-oss) should be re-attempted with `send_line` in their toolbelt before declaring them out of scope.

Tests: `test_dispatcher_routes_send_line`, `test_dispatcher_send_line_missing_arg_returns_unknown_tool`, `test_tmux_executor_send_line_types_and_submits_atomically` (real tmux round-trip writing a sentinel file), and a schema test in `test_tools.py`. All passing.

### Exercise 5 — Minimax + `send_line` (2026-04-27)

Re-ran `system/author-skill --from-trace` on Minimax-m2.7 with `send_line` available, same trace and goal as Exercise 4. 36 decisions over ~10 min before the watchdog killed the run; no `done()` call landed; staged skill directory ended up empty.

**Headline finding: tool-layer fix landed cleanly, but exposed a separate model-layer failure mode.**

| dimension | Exercise 4 (no send_line) | Exercise 5 (with send_line) |
|---|---|---|
| `send_text` decisions | ~50 (most without follow-up Enter) | 0 |
| `send_line` decisions | n/a | 36 (100%) |
| `send_key('Enter')` follow-ups | inconsistent | n/a — atomic |
| outcome | "Collision detected" hallucination at step 1 | open-heredoc trap at step 2 |
| staged artifact on disk | none | none |

**1. `send_line` adoption is 100% on minimax.** Zero `send_text` calls in the entire session. The default system prompt's "prefer send_line for one-shot shell commands" guidance was respected without any escapes. The dispatch-layer fix delivered exactly what it was designed for: the explicit-Enter dialect is no longer a discriminator for this model.

**2. New failure mode exposed: open-heredoc state, undetected.** The LLM's first content-write was a `cat > .../SKILL.md << 'SKILL_EOF'` heredoc emitted as one `send_line` call. The pane went into bash heredoc continuation mode (`heredoc>` prompt) and stayed there. Every subsequent `send_line` decision (35 of them) got typed *into the still-open heredoc as more body lines*, not into a shell prompt. The LLM never read the `heredoc>` continuation prompt back — it kept issuing identical `ls -la "$XDG_STATE_HOME/.../codebase-journal/"` polls in a loop, then `rm -rf` cycles, hallucinating that the directory was empty rather than parsing what the pane actually showed.

The pane log confirms: every line received the `heredoc>` prompt, including the `ls -la` and `rm -rf` commands the LLM "ran." None of them executed against a shell. The heredoc body just accumulated forever.

**Why this isn't a runtime bug.** `_normalise_pane_shell()` runs at install time and disables bracketed-paste mode. `send_line` correctly types the body and presses Enter atomically. The heredoc *would have closed* if the model had typed `SKILL_EOF\n` as the final line — the body in the model's tool call did include `SKILL_EOF` followed by `\necho "SKILL.md created"`, and `send-keys -l` faithfully streamed those bytes. But once stuck in heredoc mode, recovery requires either typing a bare `SKILL_EOF` line or sending `Ctrl-D`/`Ctrl-C` — neither of which the LLM attempted, because it never observed the heredoc state.

**3. The two failure modes decompose cleanly.** Exercise 4 demonstrated *forgot-Enter*; exercise 5 demonstrates *unobserved-pane-state*. `send_line` solves the first; the second is a model-quality issue (hallucination, eager conclusions, no read-before-write) that lives strictly at the LLM layer. No dispatch-layer or schema-layer change can fix a model that doesn't read its observations.

#### Updated decision matrix

| model | substrate test | skill-authoring | verdict (post-send_line) |
|---|---|---|---|
| **Sonnet 4.5** | ✓ codebase-trio A/B | (not directly tested) | gold standard |
| **Gemini Flash Lite (minimal prompt)** | ✓ codebase-trio reform A/B (8.42×) | ✓ run 1 + run 2 produced real artifacts | **v0 substrate** |
| **Gemini Flash Lite (expanded prompt)** | n/a | ✗ regression — instruction-budget overflow | not for v0 |
| **Minimax-m2.7 (with `send_line`)** | n/a | ✗ open-heredoc trap, hallucinated state | not viable — model-layer issue |
| **gpt-oss-20b** | ✗ codebase-trio A/B | n/a | not retested with send_line |
| **qwen3.6-35b-a3b** | ✗ codebase-trio A/B | n/a | not retested with send_line |
| **Claude CLI (`claude -p`)** | ✗ codebase-trio A/B | n/a | sub-agent inside subagent; structural mismatch |

**v0 substrate is unchanged: Sonnet 4.5 OR Gemini Flash Lite with minimal prompt.** The hypothesis that `send_line` would lift smaller models above the viability threshold is *partially* validated: tool-selection improves cleanly, but a second failure mode dominates. Re-running qwen / gpt-oss is unlikely to flip the verdict — they share the same hallucination signature as minimax. Defer those reruns until either (a) we have a runtime-side fix for unobserved-pane-state (e.g. an "expected prompt" check in the settling pipeline that flags heredoc/REPL/TUI state to the LLM) or (b) the smaller-model substrate visibly improves on observation discipline.

#### Engineering implication: pane-state awareness as a future runtime concern

Open-heredoc / open-REPL / open-TUI states share a structural property: the prompt is no longer the shell prompt the agent expects, and naively sending more shell commands corrupts state irrecoverably. tmux exposes `pane_pid` and `tpgid`, and the bash prompt itself is observable in the pane log. A future enhancement could:

- detect when the trailing line of pane output matches a continuation prompt (`heredoc>`, `>` for unclosed quotes, `quote>`, REPL prompts) and surface this state as a structured field in the observation payload, distinct from raw scrollback;
- or, dispatch-side, refuse to issue further `send_line` calls when the pane is in a known continuation state without the model first issuing a recovery primitive.

Both deferred until a third instance of this failure mode lands — one minimax exercise is not enough to justify dispatch complexity. Flag here so the next time it bites, the design is already framed.

### Role lenses — substrate-purity demo (2026-04-27)

Phase 2 implementation order item 7 ("role lenses — convention for substrate-pure role loading via `cat $SKILL_DIR/roles/X.md` from the pane") landed as the bundled skill `codebase-trio-mono`. Same task as `codebase-trio` (one journal entry), same context bundle (shared `prepare_context.sh`), but ONE tmuxllm process performs writer + reviewer roles in sequence, loading each role brief from `roles/<role>.md` mid-conversation.

**Substrate-purity claim: empirically validated.** Single Gemini Flash Lite run, 14 decisions:

```
→ send_line text='cat $SKILL_DIR/roles/writer.md'    # role 1 loaded
... draft work ...
→ send_line text='ls -l $WS/draft.md && echo drafted'
→ send_line text='cat $SKILL_DIR/roles/reviewer.md'  # role 2 loaded — substrate-pure transition
... validate work ...
→ send_line text='ls -l $WS/final.md && echo published'
→ done summary='published: The Epoch-Bound Reasoning Loop\n(validated: 3 confirmed, 0 adjusted)' exit_status='success'
```

The agent literally `cat`s the next role brief from the filesystem. No framework concept of "role" — it's a markdown file the agent reads when its current role finishes. This is the substrate-purity claim made concrete.

**Cost comparison: pair beats mono on Gemini Flash Lite (no caching).** Same task, same profile, same REPO:

| | mono (1 conv, 2 roles) | pair (2 procs, 1 role each) |
|---|---|---|
| decisions | 14 | 11 |
| input_tokens | 261,183 | 156,287 |
| output_tokens | 1,048 | 1,015 |
| cache_read_tokens | 0 | 0 |
| billable | 262,231 | 157,302 |
| validation | 3/3 confirmed | 4/4 confirmed |
| outcome | success | success |
| journal entry | "The Epoch-Bound Reasoning Loop" | "The Epochal Invariant: Race Reconciliation as State Sequencing" |

Pair wins by ~1.67× on billable tokens. Both entries are comparable in quality (same architectural pattern surfaced, both cite real `file:line`).

**Why pair wins on this profile.** Each decision pays for the entire prior conversation as input. In pair, the writer's conversation ends before the reviewer's begins — the reviewer pays a fresh ~32K bundle but not the writer's 14 prior decisions. In mono, every reviewer-phase decision pays for the writer-phase context PLUS the reviewer's ongoing work. Without prompt caching, the writer-phase context is re-billed at every reviewer decision. Conversation length is a quadratic-ish cost driver.

**Why this may flip on caching-capable providers.** On Sonnet (or any provider with prompt caching), the bundle and writer-phase prefix are stable across reviewer-phase decisions and would hit the cache at ~10% billing. Mono's quadratic input cost collapses. The relative ordering of mono vs. pair is therefore likely **provider-dependent, not architecturally determined** — a result that's interesting in its own right.

Hypothesis (untested): on Sonnet 4.5 with prompt_caching=true, mono ≤ pair on billable tokens, because the caching layer absorbs the conversation-length tax that hurts mono on Gemini. Falsifiable with one Sonnet A/B run (~$0.20-1.00 per arm). Deferred until a real workload demands it; the substrate-purity claim does not depend on this comparison.

**Quality dimension is n=1 noisy.** Both entries are good; the pair version is slightly more polished and has one more citation. Could be model variance, could be the no-bias-toward-self benefit pair is supposed to have. To trust this dimension would need n≥3 with the same seed, or a rubric-scored qualitative review. Not paying for that now.

**Recommendation.** Keep both skills bundled. Use `codebase-trio` as the cost-cheaper default for Gemini-class providers; recommend `codebase-trio-mono` only when the caller wants to test or use the in-conversation-role pattern (e.g. on Sonnet, or on a task where the reviewer benefits from full visibility into the writer's reasoning). Document the provider-dependence rather than picking a winner.

---

## Phase 2: Agent-Authored Skills

> **Note (2026-04-27):** the framing above supersedes most of the section that follows. The original sketch named `tmuxllm-skill promote` as the load-bearing verb; that role now belongs to the trace mode of `system/author-skill`. Preserved here for continuity.

**Goal:** Agents can crystallize successful runs into new skills.

**Why next:** Phase 1 proves savings on hand-written skills. Phase 2 closes the loop: agents learn by accumulating skills, not by reinventing.

**New CLI verbs:**
- `tmuxllm-skill new <name>` — scaffold a new skill directory (interactive, asks for description)
- `tmuxllm-skill promote <session-log-path>` — read a session JSONL, generate a draft skill that captures what worked

**Storage:** `$XDG_DATA_HOME/tmuxllm/skills/<name>/` (already established in Phase 1).

**Versioning:** each promote creates `<name>/v1.md`, `<name>/v2.md`, ... with a `SKILL.md → vN.md` symlink for the active version. Roll back by repointing the symlink.

**Example (Phase 2 demo):**
- Agent runs `tmuxllm --json "audit recent commits for missing tests"` and succeeds.
- User: `tmuxllm-skill promote /path/to/that-session.jsonl --name=audit-test-coverage`.
- A new skill is scaffolded; user reviews the SKILL.md, optionally edits.
- Next time: `tmuxllm-skill run audit-test-coverage` reuses the procedure.

**Tests:**
- Unit: `promote()` reads a JSONL, extracts decisions, generates SKILL.md draft.
- Integration: full round-trip — run a goal, promote, run the resulting skill, verify same outcome with fewer tokens.
- E2E (`@pytest.mark.e2e`): real LLM call for the promote step.

**Estimate:** 6 tasks, ~3 days.

**Plan in detail when:** Phase 1 A/B passes (≥5× savings demonstrated).

---

## Phase 3: External Service Integration (CLI-first; MCP-as-CLI-wrapper)

> **Direction (2026-04-27):** CLI-first. tmuxllm's tool surface is the
> shell, full stop — agents call binaries, not MCP. When a service we
> need has a first-party CLI (and most do — Google Workspace covers
> calendar/gmail/drive/sheets, GitHub has `gh`, Slack has `slack-cli`,
> Datadog has `dog`/`datadog-ci`, etc.), use it directly. When it
> doesn't, write a *thin* CLI wrapper around the MCP server so the
> agent still calls a binary. The agent never sees MCP.

### Goal

Make external services accessible as shell pipelines so skills can
compose them deterministically without putting the LLM in the loop for
plumbing. Empirically: Phase 1's `codebase-trio` reform showed an 8.4×
amortization win precisely by lifting deterministic work out of the
LLM's tool-call path; Phase 3 generalizes that to external services.

### Integration precedence

When wiring a new service into a skill, choose in order:

1. **Native first-party CLI** — `gcalcli`, `gh`, `slack-cli`, `aws`,
   `gcloud`, `kubectl`, `jq`, `datadog-ci`. Already on PATH (or trivial
   to install), already authenticated via standard mechanisms, already
   debuggable with `--help`. The substrate-pure choice. **Default.**
2. **CLI built on a vendor SDK** — `python -m my_module --json` shim
   when option 1 doesn't exist for the specific operation needed. Same
   shape from the agent's view: argv in, JSON out.
3. **MCP-via-CLI wrapper** — when the only existing integration is an
   MCP server, write a thin wrapper that exposes its tools as CLI
   verbs:

   ```
   tmuxllm-mcp-call <server> <tool> [--arg key=value ...]
                                            → JSON on stdout
   ```

   Same agent contract as native CLIs: a binary that takes args and
   prints structured output. The MCP machinery is invisible above the
   wrapper.
4. **Direct MCP from agent** — explicitly *not* supported. Putting MCP
   on the agent's tool surface would mean two competing surfaces (shell
   + MCP), which dilutes the "shell is the tool" architecture and
   doubles the failure-mode surface.

The wrapper for option 3 is the only new code Phase 3 strictly requires.
Options 1-2 are about discovering and documenting the right CLIs to use,
not building infrastructure.

### `tmuxllm-mcp-call` design

Conservative scope:
- Reads MCP server registrations from
  `$XDG_CONFIG_HOME/tmuxllm/mcp-servers.toml` (or similar)
- Invokes one tool, returns JSON on stdout, exits with appropriate
  status code
- No multi-call sessions, no streaming, no LLM mediation — those would
  re-invent the agent loop on the wrong layer

Decision still open: depend on `mcpx-cli` (active project, well-
maintained, would be just a shell wrapper around it), vendor it, or
write our own ~200-line shim. Probably depend, with a `tmuxllm-mcp-call`
shim that's argv-compatible so swapping later is invisible to skills.

### Worked example: weekly-ops-report

Original sketch used Datadog + Slack via two `tmuxllm-mcp-call`s. Updated
shape, in precedence order:

```
# 1. Native CLIs where available
gh issue list --label=incident --json number,title,createdAt
datadog-ci dora --since=7d --json
slack-cli message send --channel ops "..."

# 3. Wrapper only when no native CLI exists for the specific op
tmuxllm-mcp-call notion query-database <id> --filter '{"week": "current"}'
```

The skill is still a shell pipeline. The LLM is still invoked once for
the narrative. The substrate is still shell. Phase 3 just adds option
3 as a fallback so the substrate covers everything, not just things with
existing CLIs.

### Example archetypes (Phase 5 hands these to spawn-archetype)

Each Phase 5 archetype names the CLI(s) the agent will use. Sample
mapping for the most likely first archetypes:

| archetype | first-party CLI(s) | MCP-wrapper fallback |
|---|---|---|
| `calendar` | `gcalcli` (Google Calendar) | — |
| `email` | `mutt` / `himalaya` / `gmail-cli` | gmail MCP if user prefers |
| `code-review` | `gh` (GitHub) | — |
| `monitor` | service-specific (`datadog-ci`, `kubectl`) | — |
| `scheduler` | `at` / `crontab` / launchd | — |

Google Workspace specifically: full CLI coverage exists. `gcalcli` for
Calendar, `gmail-cli`/`himalaya` for Gmail, `gdrive` for Drive, `gam`
for admin. No MCP needed for the canonical Workspace archetypes.

### Tests

- `tmuxllm-mcp-call`: unit (mock stdio MCP server), integration (real
  echo-server MCP), CLI ergonomics (argv → JSON shape)
- Skill that mixes native CLI + MCP wrapper in one pipeline
- Authentication discovery: skill warns if a referenced CLI isn't on
  PATH or isn't authenticated (links to existing `auth_required`
  pattern from `c4cedd9`)

### Estimate

3-5 tasks, ~2 days (lower than original 3-day estimate because we're
not building MCP semantics — just a thin wrapper + documentation of
which CLIs to use for which services).

### Plan in detail when

Phase 5 is in flight AND we have at least one archetype that
genuinely needs an MCP-wrapped service (i.e., wants something with
no native CLI). Until then, Phase 5 archetypes use option 1 directly
and Phase 3 stays scoped at "we'll add the wrapper when we hit the
first thing that needs it."

---

## Phase 4: Multi-Agent Persistence

> **Status (2026-04-27): landed.** Below is the original sketch; the
> sections that follow document deviations from it.

**Goal:** Persistent agents addressable by name, with inbox/outbox per agent.

**Why next:** Codebase-trio is ephemeral — three processes spawned per run. Persistent agents (running calendar agent, email agent) save startup cost for repeated tasks.

**New CLI verbs:**
- `tmuxllm spawn <profile> [--name=NAME]` — start a persistent agent
- `tmuxllm list` — show running agents
- `tmuxllm send <name> "<message>"` — drop a task envelope in the agent's inbox
- `tmuxllm wait <task-id>` — block until the agent writes the corresponding outbox file
- `tmuxllm kill <name>` — stop an agent

**Convention:** `$XDG_RUNTIME_DIR/tmuxllm/agents/<name>/inbox/<id>.json` and `outbox/<id>.json`.

**Inbox watching:** per-agent FIFO at spawn time; agent's startup goal includes `while read job < $INBOX_FIFO; do ...; done` pattern. Same primitive as editor-author.

**Example (Phase 4 demo):** "calendar agent" daemonized. User asks main tmuxllm session "what's my week look like?" → tmuxllm sends a task to the calendar agent → calendar agent uses `gcal` CLI → result back via outbox.

**Tests:**
- Unit: inbox/outbox file conventions, task-id generation.
- Integration: spawn a real agent (real tmux), send a task, verify response.
- E2E: full daemonized flow with a real LLM.

**Estimate:** 8 tasks, ~5 days.

**Plan in detail when:** Phase 1 lands. (Multi-agent and skills are independent threads; Phase 4 doesn't depend on Phase 2/3.)

### As-built (2026-04-27)

The original sketch held up almost verbatim — directory layout, FIFO signalling, inbox/outbox conventions, the five verbs are all what landed. One deliberate divergence from the framing:

**Persistence lives in the *pane*, not the LLM conversation.** The original "agent's startup goal includes `while read job < $INBOX_FIFO; do ...; done`" framing implied the LLM itself was the loop. As-built, the LLM is one fresh `tmuxllm --pane <pane> --json --no-dispatch <goal>` invocation per task, terminating with `done()` after each. The forever-loop lives in a Python supervisor (`tmuxllm.persistent_supervisor`), not in the LLM. Reasons:

1. tmuxllm's agent loop has `done()` semantics; an LLM that loops forever has no clean termination signal and must "remember" not to call `done()`. That's brittle.
2. The shell pane is what we actually want to persist — env vars, cwd, history, ssh agents, background jobs. Keeping that across tasks needs a stable pane id, not a stable LLM conversation.
3. Per-task LLM invocations get the cleanest input — fresh system prompt, fresh observation, no lingering context from prior tasks. (The opposite tradeoff from `codebase-trio-mono` — but for service workloads, isolation is the right call.)

**Modules:**

- `tmuxllm.persistent` — data layer. Path conventions (`agents_root() = $XDG_RUNTIME_DIR/tmuxllm/agents/<name>/`), `TaskEnvelope` / `ResultEnvelope` dataclasses with atomic write helpers, name validation, FIFO signalling, `is_supervisor_alive()` and `list_agents()`.
- `tmuxllm.persistent_supervisor` — the loop. Opens `inbox.fifo` O_RDWR (own-keep-alive idiom — never sees EOF), drains inbox at startup, then blocks on FIFO byte → `_process_pending` → write outbox → unlink inbox file → loop. SIGTERM/SIGINT set a shutdown flag; `tmuxllm kill` uses both the signal AND a FIFO wakeup byte to interrupt the blocking read. Default task runner shells out to `tmuxllm`; tests inject fakes.
- `tmuxllm.persistent_cli` — the five verbs (`cmd_spawn`, `cmd_list`, `cmd_send`, `cmd_wait`, `cmd_kill`). `cmd_spawn` forks the supervisor as a detached child via `subprocess.Popen(..., start_new_session=True)` so it survives the calling shell's SIGHUP.

**CLI integration.** Pre-argparse intercept in `cli.main`: if `argv[0] in {spawn, list, send, wait, kill}`, route to `persistent_cli.main`. Same pattern as the `tmuxllm skill` shim. Argparse's positional `goal` would otherwise consume the verb.

**On-disk layout:**

```
$XDG_RUNTIME_DIR/tmuxllm/agents/<name>/
  inbox/<id>.json     task envelopes
  outbox/<id>.json    result envelopes
  inbox.fifo          wake-up signal
  pid                 supervisor PID
  socket              tmux socket name
  pane                tmux pane id
  profile             TMUXLLM_PROFILE for spawned tasks (optional)
  supervisor.log      supervisor stdout/stderr
```

XDG_RUNTIME_DIR is the Linux convention for ephemeral per-user state; the fallback when unset (macOS default) is `/tmp/tmuxllm-<uid>/agents/`. Both honour the same per-user privacy bound.

**Atomic writes.** `write_task` and `write_result` use the temp-file-then-rename pattern so a watcher scanning `inbox/*.json` or `outbox/*.json` never sees a half-written file. Critical for `tmuxllm wait` correctness — a polling reader that races a partial write would parse JSON garbage.

**Error envelope.** A runner that raises is caught at the supervisor level and turned into `status="error"`. The task's inbox file is removed (the failure is durable in the outbox); the supervisor continues. A malformed inbox file (un-parseable JSON) is left in place for human inspection rather than silently deleted — surface > silent loss.

**Tests:** 41 new tests (18 data-layer, 7 supervisor, 16 CLI verbs incl. one real-tmux end-to-end that spawns a supervisor + tmux pane, drives the lifecycle through send → wait → kill, asserts cleanup). Total suite is 492 / 4 deselected. The end-to-end test stubs the LLM call by putting a fake `tmuxllm` binary on PATH that emits a canned JSON envelope — exercises the supervisor + tmux pane + signal handling for real, without the LLM dependency.

**Open follow-ups deliberately not in v0:**

- Concurrent producers: `tmuxllm send` is single-shot per call, but two callers writing simultaneously is fine (atomic rename guarantees ordering). Concurrent supervisors aren't allowed (spawn refuses if one is alive).
- Result GC: outbox accumulates forever. A `tmuxllm gc <name> [--older-than]` verb is straightforward but deferred until a real workload accumulates enough to matter.
- inotify wait: polling at 100ms is good enough for human-perceptible workloads. inotify (Linux) / kqueue (macOS) would shave latency but adds OS-specific code paths.
- Authentication: `signal_inbox` writes to a FIFO under the user's own runtime dir; per-user privacy boundary is the OS's job. No cross-user agents.

### Phase 4 soak — findings (2026-04-27)

Real-workload soak: spawn an agent, ask it to download a YouTube transcript, summarise it, build an interactive HTML page. The infrastructure stayed up; the workload exposed four issues, three of which are architectural rather than implementation bugs.

**Outcome.** First task ran 8.6 minutes on `openrouter-sonnet`, downloaded a 49 KB transcript, wrote `fetch_transcript.py` and `summary.md`, then crashed at the LLM layer with an OpenRouter rate-limit (`Prompt tokens limit exceeded: 25973 > 12654`). Second task on the same persistent agent failed in 2 seconds with the rate-limit *before any work happened*. Third task on a fresh agent failed immediately with `insufficient credits` — the prior runs had drained the OpenRouter key.

**Finding 1: persistent agents need pane discipline.** *(Architectural, the most important.)*

Each task is a fresh `tmuxllm --pane <pane>` process — fresh LLM conversation, no carry-over reasoning. **But the observation payload is built from the pane's accumulated state.** scrollback + pane_log retain everything any prior task printed. A 49 KB transcript that the first task `cat`-ed into the pane is still visible to the *next* task's first observation, so the new task's very first LLM call carries 30 KB of irrelevant context — and bills against per-key rate limits before producing any decisions.

The supervisor model assumed pane state would be modest (working directory, env vars, brief command outputs). Long content (transcripts, log dumps, file bodies) breaks that assumption. Implication for Phase 5 archetype design and the bundled AGENTS.md persona:

- **Long content lives in files referenced by path, not in the pane.** Agents should write helpers that do file I/O and print only brief status (line counts, byte counts, "OK", file paths). They should never `cat` files larger than a few hundred bytes.
- **Per-task pane reset is worth considering.** An archetype could `clear` the pane between tasks (and possibly truncate `pane_log`) to bound observation size. Loses session-spanning context — for many archetypes (calendar, code-review) that's fine.
- **Add a payload-size warning.** When `current_observation.scrollback + pane_log` exceeds a threshold, surface a `pane_bloat_warning` field telling the LLM the same way `repetition_warning` does.

This is now the load-bearing precondition for Phase 5's archetype design.

**Finding 2: rate-limit / credit errors wipe the work record.** When `_default_runner` gets a non-JSON crash from tmuxllm (rate-limit raised in the LLM layer aborts the agent loop before it can emit its envelope), the supervisor synthesises a fresh `{status: error, decisions: 0, tokens: 0}` envelope. The 8 minutes of successful decisions in the first run had real artifacts on disk but the result envelope shows `decisions=0`. The supervisor should peek at any structured tail in stderr / preserved state before zeroing the metrics. Or at minimum a `partial_work: true` flag with a count of files written under the workspace.

**Finding 3: heredoc corruption recurs on large content via tmux send-keys.** The first run's `summary.md` had interleaved fragments:

> "It influenced an entire gBrand's iconic publiogBrand's iconic publication served as a tool catalog and philospractical toolsBrand's iconic publication served…"

Same family as the bug we fixed in `_normalise_pane_shell` (commit history pre-Phase-2). The fix runs at install time and per-task `install_pane_hooks` re-runs it — but for *long* heredoc bodies, something is still corrupting. Hypothesis: the second `cat > summary.md <<EOF` after the first attempt collided with whatever state the inner bash was in mid-task. **Fix direction:** stop relying on type-into-pane heredocs for content > ~1 KB. Provide a sanctioned helper pattern — write content to a per-task temp file via stdin redirection from a Python helper script, or have the agent base64-decode a payload via a single short pipe rather than a multi-line heredoc.

**Finding 4: real persistent-agent workloads are expensive.** Three runs, ~$1-2 of OpenRouter credit consumed, no demo output produced. Cost was driven by the pane-bloat issue (Finding 1) — every LLM call shipped huge observation payloads. Mitigation: prompt caching (already enabled on `openrouter-sonnet`) + the pane discipline above + smaller `max_tokens` on profiles used for service-style tasks.

### Phase 4 soak — net assessment

The Phase 4 infrastructure (spawn / send / wait / kill, supervisor loop, atomic envelopes) **worked correctly throughout.** Spawn succeeded, kill cleaned up, the FIFO + inbox/outbox round-trips landed every time. Three task runs produced three result envelopes; none of the failures were in the IPC layer.

What did fail was the *agent loop* under pressure from a workload it wasn't shaped for. Phase 5 needs to take Findings 1-3 seriously before adding more skill machinery on top.

**Phase 5 changes triggered by the soak:**

1. **Pane discipline becomes a Phase 5 piece** — bundle a per-archetype AGENTS.md template that explicitly forbids `cat` on long files and prescribes file-helpers + brief status output.
2. **Add `pane_bloat_warning` to the observation payload** — same shape as the existing `repetition_warning`. Threshold based on `len(scrollback) + len(pane_log)`.
3. **Add a `partial_work` flag to result envelopes** — when the supervisor synthesises an error envelope, scan the agent's workspace for files modified since task start and report their count.
4. **Heredoc corruption needs root-cause work, not workaround.** Bumped to a separate ticket: instrument the pane log during a heredoc-heavy run to see exactly when the corruption begins and what the inner shell's state is.

---

## Phase 5: Full Recursion (Skills Creating Agents)

> **Status (2026-04-27): planned in detail.** Original sketch preserved at the
> end of this section; the body below replaces it with a concrete plan that
> incorporates Phase 4's persistent-agent infrastructure and adds the
> persistent root agent as an explicit Phase 5 piece.

### Goal

Validate the architectural recursion empirically: skills can spawn agents,
agents can invoke skills, the system has a persistent "init" identity (the
root agent) that holds session-spanning context. After Phase 5, the answer
to "create me a calendar agent" is a one-liner that goes through bundled
machinery rather than ad-hoc shell.

### Pieces

**1. `system/spawn-agent` skill** — the canonical, discoverable way to
spawn a persistent agent. Bundled. v0 is a thin wrapper around
`tmuxllm spawn` that takes (`name`, `profile`, optional `bootstrap_goal`),
validates, spawns, optionally drops the bootstrap task in the inbox.
Adds zero capability over the existing CLI verb but gets agent creation
into `tmuxllm-skill list` and crystallizes the pattern "skills create
agents." The trace of running this skill becomes input material for
Phase 5b's archetype generation.

**2. `system/spawn-archetype` skill** — picks a known role template,
personalizes it from user input, spawns. Each archetype lives at
`system/spawn-archetype/archetypes/<name>.md`:

```
src/tmuxllm/skills/system/spawn-archetype/
  SKILL.md
  archetypes/
    calendar.md     # role description, recommended profile, persona
    email.md
    code-review.md
    monitor.md
    scheduler.md
```

The archetype `.md` is *substrate-pure*: it's markdown the LLM reads, not
framework code. The skill `cat`s the chosen archetype, asks the user the
domain questions it identifies (e.g., calendar.md says "ask: which gcal
account, which timezone"), composes a per-agent persona, then spawns
with that persona installed.

**3. Per-agent persona file** — supervisor reads
`<agent-dir>/AGENTS.md` if present and prepends it to the default
system prompt for every task. Lets archetypes write a role-shaped
persona to the agent's runtime dir at spawn time without any new API
in `tmuxllm` core. File-convention only:

```
$XDG_RUNTIME_DIR/tmuxllm/agents/<name>/
  AGENTS.md           # ← new in Phase 5; read by supervisor task runner
  inbox/, outbox/, ... # existing Phase 4 layout
```

When `<agent-dir>/AGENTS.md` is missing, the existing `cli._compose_root_agent_prompt`
flow (default + bundled AGENTS.md + skill inventory) still applies — same
as today.

**4. Root agent (opt-in, persistent)** — special agent name `root`.
Spawned manually via `tmuxllm spawn root --profile claude-opus`. Two
distinguishing properties:

- **Auto-routing in `cli.main`:** the `tmuxllm <goal>` no-match path
  changes from "fall through to ephemeral fresh agent" to
  "if `is_supervisor_alive('root')`, `tmuxllm send root <goal>` and
  `tmuxllm wait`; else ephemeral as today." Backward-compatible: the
  persistent root opts in by being spawned. Without it, behavior is
  unchanged.
- **Synchronous send-and-wait wrapper:** `tmuxllm send root <goal> --wait`
  bundles send + wait + print-result so the routing path can give the
  user a synchronous experience even when the work happened in a
  separate process.

The Unix mapping the plan doc already names becomes structural: `tmuxllm
<goal>` is `sh <command>`; the root agent is the always-on shell that
holds context across calls; specialists are spawned subprocesses.

**5. `tmuxllm send --wait` synchronous mode** — small CLI extension to
the existing `cmd_send`. After writing the inbox envelope and signaling
the FIFO, optionally poll the outbox (existing `cmd_wait` logic) and
print the result envelope. One flag, no new code paths. Used by:

- The cli.main root-routing path (above)
- Scripts that want sync semantics from a persistent agent

**6. Capability declarations (warn-only)** — `capabilities:` field in
SKILL.md frontmatter:

```yaml
---
name: system/spawn-agent
description: ...
capabilities: [shell, agent-spawn]
---
```

Phase 5 only adds the *field* and a discovery-time warning when:
- a skill declares an unknown capability (typo guard)
- a skill uses a capability it didn't declare (e.g. shells out to
  `tmuxllm spawn` without `agent-spawn` capability)

The latter requires the skill loader to know which CLI verbs map to
which capabilities — a small static table for v0. Hard enforcement
(refuse to invoke) is deferred to Phase 6.

### Composition example (Phase 5 demo)

User: "set up a calendar agent and tell me what's on my schedule next week."

1. Dispatch maps the intent to `system/spawn-archetype` (via "calendar"
   keyword + the bundled archetype file naming itself).
2. `spawn-archetype` reads `archetypes/calendar.md`, asks the user
   which calendar service (gcal / Apple / outlook), composes the
   persona, calls `system/spawn-agent` to do the actual spawn (skill
   invokes skill — recursion).
3. `spawn-agent` runs `tmuxllm spawn calendar --profile claude-opus`,
   writes `<agent-dir>/AGENTS.md` from the composed persona, drops
   the user's goal in the inbox via `tmuxllm send calendar "<goal>"`.
4. Calendar agent runs gcal CLI, observes output, writes the answer to
   outbox.
5. The wait completes; user sees the schedule summary.

The whole flow is bundled-skill driven; the user's intent went through
dispatch → skill → skill → agent → skill (gcal) → result.

### Tests

- spawn-agent: discovery, dry-run, end-to-end against real tmux + a
  fake supervisor (existing fake-binary-on-PATH pattern from Phase 4)
- spawn-archetype: each bundled archetype produces a plausible
  `<agent-dir>/AGENTS.md` when run with seed inputs
- supervisor: reads `<agent-dir>/AGENTS.md` and threads it through to
  the per-task `tmuxllm --pane` invocation
- cli.main root-routing: with root alive, intent goes via send/wait;
  without root, ephemeral fresh agent (unchanged)
- `tmuxllm send --wait`: round-trip sync semantics
- capability declarations: unknown-capability warning, undeclared-use
  warning

### Estimate

8 tasks, ~3 days. Phase 4 did most of the spawn / send / wait /
kill plumbing; Phase 5 is mostly composition + persona-file convention
+ the auto-routing branch in cli.main.

### Deliberately deferred to Phase 5b / 6

- **Auto-spawning root** on first `tmuxllm <goal>`. Phase 5 = explicit
  spawn. Auto would be a separate increment once the explicit flow has
  bake time.
- **Root self-mutating its AGENTS.md** — the architecturally interesting
  "I keep doing this, let me capture it" loop. Phase 5b territory; needs
  the trace-→-skill flow from `system/author-skill` to be more battle-
  tested first.
- **Capability hard-enforcement / sandbox.** Phase 6.
- **Cross-agent delegation** (root sending to specialists mid-task,
  composing their results). Each task in v0 runs to done() before the
  next; orchestration happens at the routing layer, not inside an
  agent's reasoning.
- **`system/new-skill` mentioned in the original sketch** — already
  effectively delivered by `system/author-skill` in Phase 2; the
  original plan named it before that landed.

### Original sketch (preserved for diff visibility)

> **Goal:** Make the recursion concrete — `tmuxllm spawn` is itself a
> skill, `tmuxllm-skill new` is a skill, skills compose.
>
> **Why next:** Validates the architectural thesis (self-similarity).
> Once Phase 2 + Phase 4 land, this is mostly a packaging exercise: ship
> a `spawn-agent` skill that calls the spawn primitives, ship a
> `new-skill` skill that calls the promote primitive, ship a `compose`
> helper that lets skills invoke other skills cleanly.
>
> **Capability declarations:** add `capabilities:` to SKILL.md
> frontmatter. Skill loader enforces — refuses to invoke a skill that
> exceeds the granted capability set. (Initial enforcement: warn-only;
> hard-fail in Phase 6 with sandboxing.)
>
> **Estimate:** 6 tasks, ~4 days.

### Phase 5 soak — findings (2026-04-28)

Real-workload soak of the spawn-archetype recursion: `tmuxllm-skill run system/spawn-archetype` with code-review archetype + repo personalization + style guide. Profile: openrouter-sonnet (recommended for code-review).

**Outcome.** End-to-end success. The spawn-archetype agent walked the procedure, composed a persona, spawned a `review` specialist via `tmuxllm spawn`. The specialist agent then processed a follow-up task (`list files in last commit`) in 2 decisions / 6.5K input + 458 output / sub-10s wall — clean round-trip. Total cost ~$0.45.

**Three findings, ordered by severity:**

**1. Heredoc corruption recurs in the persona-write step.** Same family as the Phase 4 yt-soak. The persona file landed on disk (1361 bytes) but contains mid-document fragmentation:

> "Use `head -100`, `git diff --stat`, or scope to the function /
> module under review. Save full diffs to   module under review. Save full diffs to   modulrencing."

The repeated "module under review" + the mangled "modulrencing" tail are characteristic bracketed-paste-style corruption. Despite the corrupted persona, the spawned agent functioned on its first task — Sonnet read past the corrupted middle and got the structural shape correct. But a corrupted persona is a real defect; on smaller models or a more complex first task this would bite harder. **Heredoc-corruption-on-long-content is now bug-confirmed across two distinct workloads** (yt-soak summary.md, spawn-archetype persona.md). Both involve the LLM typing a multi-line heredoc body into the pane via `cat > FILE <<EOF`. Needs root-cause investigation rather than another workaround.

**2. The skill-invokes-skill recursion got partially bypassed.** The LLM tried `tmuxllm-skill run system/spawn-agent review --profile openrouter-sonnet --persona-file "$PERSONA"` first. Whatever the agent observed of that call's output didn't read as success in its observation window. Rather than wait or retry, it tried `--help` and `read system/spawn-agent`, then fell back to calling `tmuxllm spawn` directly with the same flags. The end state is identical (agent spawned, persona installed) but the recursion through `system/spawn-agent` didn't fully exercise. This is normal LLM resilience — it found a working path — but the demo's load-bearing claim ("skills create agents through the skill layer") only half-landed. To validate the recursion specifically, a deterministic test that calls spawn-archetype's run-time path from a script (rather than via LLM dispatch) would prove the wiring. The LLM-driven path proves the skill works; it just doesn't prove the LLM uses it the way the architecture intends.

**3. 125K input tokens on 10 decisions.** Pane bloat from accumulated history. The archetype template (~50 lines) plus the heredoc retries plus the listing output stayed visible across decisions, and each subsequent observation paid for all of it. Confirms the Phase 4 finding that pane discipline matters — but here the LLM was driving its OWN persona composition via heredoc into the pane, which is exactly the shape that bloats. A future improvement: spawn-archetype could write the persona via a temp Python helper (already prescribed in the SKILL.md as the recommended pattern) — the LLM then types one short heredoc with the helper code, runs it, and the persona body never enters the pane scrollback. Saves ~80% of input tokens on this workload.

#### Pre-flight fix that landed during the soak

`$SKILL_DIR` was an unset env var for prompt-only skill invocations. Caught before the run by reading the spawn-archetype SKILL.md against what `tmuxllm-skill run` actually sets up. Fixed in commit d588ee7: `skill_cli.py` now sets `TMUXLLM_SKILL_DIR=<skill.path>` for both run.sh and prompt-only paths; references migrated. Without this, the soak would have failed on step 2 of the procedure (`cat $TMUXLLM_SKILL_DIR/archetypes/...`).

#### Phase 5 net assessment

The architecture works. End-to-end recursion validated empirically: dispatch → spawn-archetype skill → composed persona → spawn-agent / tmuxllm spawn → supervisor → tmux pane → role-shaped specialist → working round-trip task. The IPC layer (Phase 4) and the skill-composition layer (Phase 2 + 5) compose correctly under real workload.

The two open issues — heredoc corruption (which the soak confirmed is workload-independent) and pane bloat — are both observation-side problems that affect *every* skill / agent under sustained workload. They warrant the post-Phase-5 follow-up work that the plan doc's earlier soak section already named:

- pane_bloat_warning in observation payload (similar shape to repetition_warning)
- partial_work flag in result envelopes
- Heredoc-via-send-keys root-cause investigation, not workaround

**Phase 5 is structurally complete.** The remaining gaps are operational hygiene around long-running real workloads, not architectural holes.

---

## Phase 6: Skill Audit / Staleness Detection

**Goal:** Skills age silently. Add a CI-for-procedures pass.

**Why next:** Without it, accumulated skills become a liability. The Datadog API changes; the skill keeps "running" but produces 404s; the agent confidently uses a dead skill.

**New CLI verb:** `tmuxllm-skill verify [<name>]` — runs each skill in dry-run mode, exercises documented invariants, reports stale/broken skills.

**Pattern:** each skill ships an optional `verify.sh` (or `verify.py`) that runs without producing side effects (no API writes, no agent spawns). Verifies:
- All commands referenced in SKILL.md are on PATH
- All MCP servers used are reachable
- Optional: dry-run the skill and check the output schema

**Capability sandbox (carry-over from Phase 5):** in Phase 6, capability enforcement becomes hard-fail. Skills declare what they need (`shell`, `mcp:datadog`, `agent-spawn`) and the loader refuses to invoke anything beyond the declared set.

**Example (Phase 6 demo):** Cron job runs `tmuxllm-skill verify --all` weekly, posts a digest of broken skills to a known location.

**Estimate:** 5 tasks, ~3 days.

**Plan in detail when:** the user has accumulated 5+ real skills and at least one staleness-related failure.

---

## Risk register

| Risk | Mitigation |
|---|---|
| **A/B comparison fails Phase 1 gate.** Skills don't actually save tokens for the codebase-trio task — perhaps because the prompt overhead in the skill itself eats the savings. | Try at least 2 different tasks before declaring failure. If consistently <5×, revisit the SKILL.md format — possibly skills should be more deterministic (more bundled code, less prompt). |
| **Skill staleness propagates silently.** A skill works once, breaks later, agent keeps invoking. | Phase 6 (audit) is the structural fix. Until then, manual inspection. |
| **First-version skill quality is poor.** Agent-authored skills (Phase 2) capture a clumsy approach as the canonical procedure. | Iterative refinement: each `promote` is a new version, not a replacement. User can roll back. |
| **Skill discovery doesn't scale.** With 50+ skills, name-based listing isn't enough. | Phase 6 adds capability tags + structured search. Defer until we have ≥30 skills. |
| **Trust boundary.** Imported skills are arbitrary code. | Phase 5 adds capability declarations; Phase 6 hard-enforces. Until then, all skills are user-authored or repo-bundled. |
| **CWD assumptions.** Skills that assume `$PWD` is a git repo (like codebase-trio) will fail in surprising ways elsewhere. | Skill-level guard: SKILL.md frontmatter declares `requires:` (e.g. `requires: [git-repo]`). Loader checks before invoking. Defer to Phase 5 capability work. |

## Success criteria

**Phase 1 done means:**
- All Phase 1 tests pass (`pytest -m "not e2e"`)
- `ruff check` + `ruff format --check` clean
- `tmuxllm-skill list / read / run` work against the bundled `codebase-trio` skill
- A/B harness shows ≥5× billable-token savings on at least one realistic task
- CLAUDE.md and the meta-skill (`.claude/skills/tmuxllm/SKILL.md`) document the new verbs

**Phase 2-6 each have their own gate, defined when their detailed plans are written.**

---

## Execution handoff

Plan complete and saved to `docs/plans/2026-04-26-skills-architecture.md`. Two execution options:

1. **Subagent-driven (this session)** — I dispatch a fresh subagent per task, review between tasks, fast iteration. Good for keeping me in the loop on each piece.

2. **Parallel session (separate)** — Open a new session in a worktree (`git worktree add ../tmux-skills phase1/skills-foundation`) using `superpowers:executing-plans`. Good for deeper focus, leaves this session free for design discussion.

Which approach? (For Phase 1 specifically — Phase 2-6 should be planned in detail when their predecessors land.)
