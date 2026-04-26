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

## Phase 2: Agent-Authored Skills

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

## Phase 3: MCP-via-CLI Integration

**Goal:** Skills call MCP servers as shell pipelines, not LLM-mediated tool calls.

**Why next:** Removes the LLM from the deterministic plumbing of every workflow. Composes naturally with skills (skill code = pipeline of CLI invocations).

**New (or wrap-existing) CLI:** `tmuxllm-mcp-call <server> <tool> [--arg key=value ...]` — invokes one MCP tool, returns JSON on stdout.

The mcpx-cli project already does this; the question is whether to depend on it, vendor it, or write a thin shim. Decision deferred.

**Example (Phase 3 demo):** A `weekly-ops-report` skill that:
- Calls `tmuxllm-mcp-call datadog list_events --since=-7d` (deterministic)
- Pipes JSON through `jq` (deterministic)
- Hands the filtered list to a 1-shot tmuxllm invocation for narrative summary (LLM-mediated)
- Posts via `tmuxllm-mcp-call slack post --channel=ops` (deterministic)

The LLM is invoked exactly once, for the narrative — not for each MCP call.

**Tests:**
- Unit: CLI call → MCP server (mocked stdio).
- Integration: real MCP server (lightweight one, e.g. echo).
- E2E: end-to-end weekly-ops-report skill against staged Datadog/Slack mocks.

**Estimate:** 5 tasks, ~3 days.

**Plan in detail when:** Phase 2 lands AND we have at least one real MCP-server integration in production use.

---

## Phase 4: Multi-Agent Persistence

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

---

## Phase 5: Full Recursion (Skills Creating Agents)

**Goal:** Make the recursion concrete — `tmuxllm spawn` is itself a skill, `tmuxllm-skill new` is a skill, skills compose.

**Why next:** Validates the architectural thesis (self-similarity). Once Phase 2 + Phase 4 land, this is mostly a packaging exercise: ship a `spawn-agent` skill that calls the spawn primitives, ship a `new-skill` skill that calls the promote primitive, ship a `compose` helper that lets skills invoke other skills cleanly.

**Capability declarations:** add `capabilities:` to SKILL.md frontmatter. Skill loader enforces — refuses to invoke a skill that exceeds the granted capability set. (Initial enforcement: warn-only; hard-fail in Phase 6 with sandboxing.)

**Example (Phase 5 demo):** A user asks Claude Code via the tmuxllm skill: "set up an email agent and have it find unanswered customer emails from the last week."

- Claude invokes `tmuxllm-skill run spawn-agent --type=email`.
- `spawn-agent` skill picks the email template, spawns the agent.
- Claude (or the spawned agent) then calls `tmuxllm send email "find unanswered customer emails from last week"`.
- Email agent uses `mutt` / IMAP / etc. via shell.
- Result via outbox.

**Tests:**
- Recursion: skill A calls skill B; verify capability checks compose.
- Capability enforcement: a skill without the `spawn` capability cannot spawn agents (warning in Phase 5; error in Phase 6).
- Composition: skill C orchestrates A + B; verify per-skill token accounting.

**Estimate:** 6 tasks, ~4 days.

**Plan in detail when:** Phase 2 and Phase 4 both land.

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
