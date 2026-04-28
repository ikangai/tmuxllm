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
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml


# Phase 5 piece 6: capability vocabulary. Skills declare what they need
# in their frontmatter:
#
#   capabilities: [shell, agent-spawn]
#
# Phase 5 is warn-only — discovery prints a stderr warning when a skill
# declares an unknown capability (typo guard) but never refuses to load.
# Phase 6 will hard-fail on undeclared use of a privileged capability.
#
# Categories:
#  - shell: arbitrary shell access (the default for any run.sh skill)
#  - network: makes outbound network requests (curl, gh, gcloud, etc.)
#  - agent-spawn / agent-send / agent-wait / agent-kill / agent-list:
#       uses the corresponding tmuxllm persistent-agent verb
#  - skill-invoke: invokes other skills (composition-pattern signal)
#  - mcp / mcp:<server>: uses an MCP server via tmuxllm-mcp-call (Phase 3)
#
# Open-ended `mcp:<server>` strings are accepted (any string starting
# with `mcp:` is treated as a service-specific MCP capability). Other
# unknown strings get a warning.
KNOWN_CAPABILITIES: frozenset[str] = frozenset(
    {
        "shell",
        "network",
        "agent-spawn",
        "agent-send",
        "agent-wait",
        "agent-kill",
        "agent-list",
        "skill-invoke",
        "mcp",
    },
)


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
    """A parsed skill — frontmatter metadata + body text + filesystem path.

    `capabilities` (Phase 5 piece 6): tuple of capability strings the
    skill declares. Empty by default — a skill that doesn't list
    capabilities is treated as 'unspecified' (warn-only in Phase 5,
    hard-fail in Phase 6 if it tries to use a privileged verb).
    """

    name: str
    description: str
    path: Path
    body: str
    capabilities: tuple[str, ...] = field(default_factory=tuple)


_FRONTMATTER_RE = re.compile(r"^---\n(.*?)\n---\n?(.*)", re.DOTALL)


def _is_known_capability(cap: str) -> bool:
    """Recognise capability strings.

    Whitelisted in `KNOWN_CAPABILITIES`, OR the open-ended
    `mcp:<server>` form (any service name after a `mcp:` prefix is
    accepted; the warn-only check just confirms the prefix is valid).
    """
    if cap in KNOWN_CAPABILITIES:
        return True
    if cap.startswith("mcp:") and len(cap) > len("mcp:"):
        return True
    return False


def parse_skill(skill_dir: Path) -> SkillSpec:
    """Parse one skill directory.

    Raises ValueError if SKILL.md lacks YAML frontmatter — the schema is
    mandatory. Skills are a contract; agents and humans rely on the
    metadata being well-formed. Unknown frontmatter keys (including the
    historical `class:` field) are tolerated — they're informational and
    no tooling branches on them.

    Phase 5 piece 6: reads the optional `capabilities` list. Unknown
    capability strings get a stderr warning (typo guard) but the parse
    still succeeds — Phase 5 is warn-only. The capability check is
    static (frontmatter contents only); it doesn't grep the run.sh for
    undeclared use yet — that's Phase 6 territory.
    """
    md = (skill_dir / "SKILL.md").read_text()
    m = _FRONTMATTER_RE.match(md)
    if not m:
        raise ValueError(
            f"{skill_dir / 'SKILL.md'}: missing or malformed frontmatter "
            f"(must start with `---\\n<yaml>\\n---\\n`)",
        )
    frontmatter = yaml.safe_load(m.group(1)) or {}

    # Capabilities: tolerate missing field or non-list (treat as empty).
    raw_caps = frontmatter.get("capabilities") or []
    if not isinstance(raw_caps, list):
        print(
            f"tmuxllm-skill: {skill_dir / 'SKILL.md'}: `capabilities` must be "
            f"a list, got {type(raw_caps).__name__} — ignoring",
            file=sys.stderr,
        )
        raw_caps = []
    capabilities: list[str] = []
    for cap in raw_caps:
        if not isinstance(cap, str):
            print(
                f"tmuxllm-skill: {skill_dir / 'SKILL.md'}: capability entry "
                f"{cap!r} must be a string — skipping",
                file=sys.stderr,
            )
            continue
        if not _is_known_capability(cap):
            print(
                f"tmuxllm-skill: {skill_dir / 'SKILL.md'}: unknown capability "
                f"{cap!r} (known: {sorted(KNOWN_CAPABILITIES)}, plus "
                f"`mcp:<server>` for service-specific MCP). Phase 5 is "
                f"warn-only; the skill will load.",
                file=sys.stderr,
            )
        capabilities.append(cap)

    return SkillSpec(
        name=frontmatter["name"],
        description=frontmatter.get("description", ""),
        path=skill_dir,
        body=m.group(2),
        capabilities=tuple(capabilities),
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
