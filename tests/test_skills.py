"""Tests for skill discovery and parsing."""

from __future__ import annotations

import pytest

from tmuxllm.skills import SkillSpec, discover_skills, parse_skill  # noqa: F401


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


def test_parse_skill_tolerates_unknown_frontmatter_keys(tmp_path):
    """Unknown frontmatter keys (e.g. the historical `class:` field) don't raise.

    Skills carry informational metadata that no tooling branches on — keeping
    parse permissive avoids breaking older bundled skills when the schema
    evolves.
    """
    skill_dir = tmp_path / "extra"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: extra\ndescription: t\nclass: workflow\nauthor: alice\n---\nbody",
    )
    spec = parse_skill(skill_dir)
    assert spec.name == "extra"
    assert spec.description == "t"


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


def test_discover_skills_walks_namespaces(tmp_path):
    """Directories without SKILL.md are namespaces — recurse to find skills.

    A skill name like `system/author-skill` maps to a nested directory
    layout `<root>/system/author-skill/SKILL.md`. The intermediate
    `system/` dir has no SKILL.md and must not be treated as a (broken)
    skill.
    """
    ns = tmp_path / "system"
    ns.mkdir()
    skill_dir = ns / "author-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: system/author-skill\ndescription: bootstrap\n---\nbody",
    )
    # Sibling skill at top level — both must be discovered.
    flat = tmp_path / "flat-skill"
    flat.mkdir()
    (flat / "SKILL.md").write_text("---\nname: flat-skill\ndescription: t\n---")

    skills = discover_skills([tmp_path])
    by_name = {s.name: s for s in skills}
    assert "system/author-skill" in by_name
    assert by_name["system/author-skill"].description == "bootstrap"
    assert "flat-skill" in by_name


def test_discover_skills_does_not_recurse_into_skill_subdirs(tmp_path):
    """Once a directory is identified as a skill (has SKILL.md), do not
    descend into its `roles/`, `scripts/`, `references/` subdirectories
    looking for nested skills — those are skill-internal files."""
    skill = tmp_path / "outer"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: outer\ndescription: t\n---")
    # A `roles/` subdir with what looks like a nested SKILL.md must NOT be
    # discovered as a separate skill.
    roles = skill / "roles"
    roles.mkdir()
    (roles / "SKILL.md").write_text(
        "---\nname: outer/roles/critic\ndescription: should not appear\n---",
    )

    skills = discover_skills([tmp_path])
    names = {s.name for s in skills}
    assert names == {"outer"}


def test_discover_skills_deeply_nested_namespaces(tmp_path):
    """Multi-level namespacing: `email/clients/mutt/send` is reachable."""
    leaf = tmp_path / "email" / "clients" / "mutt" / "send"
    leaf.mkdir(parents=True)
    (leaf / "SKILL.md").write_text(
        "---\nname: email/clients/mutt/send\ndescription: t\n---",
    )
    skills = discover_skills([tmp_path])
    assert {s.name for s in skills} == {"email/clients/mutt/send"}
