"""Skill discovery and parsing for tmuxllm.

A skill is a directory on disk containing SKILL.md with YAML frontmatter
(name, description). Optional bundled scripts (run.sh, *.py) sit alongside.
The substrate is shell + filesystem — skills are portable across hosts
without framework lock-in.

See docs/plans/2026-04-26-skills-architecture.md for the architectural
thesis: skills are procedures composed on the shell substrate. The plan
doc's "Phase 1 verification gate — result and reframe" explains the
amortization frame (cost(exercise) < cost(bootstrap)) that replaces the
earlier per-class multiplier criteria.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

import yaml


def default_skill_dirs() -> list[Path]:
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


@dataclass(frozen=True)
class SkillSpec:
    """A parsed skill — frontmatter metadata + body text + filesystem path."""

    name: str
    description: str
    path: Path
    body: str


_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)", re.DOTALL)


def parse_skill(skill_dir: Path) -> SkillSpec:
    """Parse one skill directory.

    Raises ValueError if SKILL.md lacks YAML frontmatter — the schema is
    mandatory. Skills are a contract; agents and humans rely on the
    metadata being well-formed. Unknown frontmatter keys (including the
    historical `class:` field) are tolerated — they're informational and
    no tooling branches on them.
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


def _walk_skill_roots(root: Path) -> list[Path]:
    """Yield every subtree directory under `root` that contains a SKILL.md.

    Walk semantics:
      - A directory with SKILL.md is a skill — yield it; do NOT descend
        further (its subdirectories are scripts/refs/roles).
      - A directory without SKILL.md is a namespace — recurse into its
        children looking for skills below.

    This lets skill names contain slashes (e.g. `system/author-skill`)
    that map to nested directories on disk: `system/` is a namespace,
    `system/author-skill/` is the skill leaf.
    """
    found: list[Path] = []
    if not root.exists() or not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        if (child / "SKILL.md").exists():
            found.append(child)
            continue
        found.extend(_walk_skill_roots(child))
    return found


def discover_skills(dirs: list[Path]) -> list[SkillSpec]:
    """Discover every skill across the given directories.

    Pass [bundled, user, project] so project-local skills shadow user
    skills shadow bundled ones on name conflict. Missing dirs are silently
    skipped (a fresh install has no user/project dir yet).

    Within each root, the discovery walks subtrees: a directory is a skill
    iff it contains SKILL.md, otherwise it's a namespace and we recurse.
    """
    by_name: dict[str, SkillSpec] = {}
    for d in dirs:
        for skill_dir in _walk_skill_roots(d):
            spec = parse_skill(skill_dir)
            by_name[spec.name] = spec
    return list(by_name.values())
