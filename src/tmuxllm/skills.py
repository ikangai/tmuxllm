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


_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)", re.DOTALL)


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
