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


def test_parse_skill_reads_capabilities_field(tmp_path):
    """Phase 5 piece 6: SkillSpec carries the declared capability tuple."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\ncapabilities: [shell, agent-spawn, mcp:gmail]\n---\nbody\n",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ("shell", "agent-spawn", "mcp:gmail")


def test_parse_skill_capabilities_default_empty(tmp_path):
    """Skills without a `capabilities` field get an empty tuple (no
    declared capabilities yet — backward compat with skills authored
    before Phase 5 piece 6)."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\n---\nbody\n",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ()


def test_parse_skill_warns_on_unknown_capability(tmp_path, capsys):
    """Typo guard: unknown capability strings get a stderr warning,
    but the parse still succeeds (Phase 5 is warn-only)."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: x\n"
        "description: t\n"
        "capabilities: [shell, agent_spawn]\n"  # underscore typo
        "---\nbody\n",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ("shell", "agent_spawn")
    err = capsys.readouterr().err
    assert "agent_spawn" in err
    assert "unknown capability" in err


def test_parse_skill_accepts_mcp_subcategory(tmp_path, capsys):
    """`mcp:<server>` is open-ended — any service name is accepted
    without warning so users can declare service-specific MCP usage
    without a vocabulary gate."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\ncapabilities: [shell, mcp:datadog, mcp:notion]\n---\nbody\n",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ("shell", "mcp:datadog", "mcp:notion")
    err = capsys.readouterr().err
    assert "unknown capability" not in err


def test_parse_skill_rejects_quoted_empty_mcp(tmp_path, capsys):
    """The bare token `mcp` is the umbrella capability and accepted.
    A quoted `'mcp:'` (empty server name) is invalid — warn. (The
    unquoted `mcp:` parses as a YAML mapping and gets caught by the
    non-string-entry filter, see test_parse_skill_warns_on_non_string_entry.)"""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\ncapabilities: ['mcp:']\n---\nbody",
    )
    parse_skill(skill_dir)
    assert "unknown capability" in capsys.readouterr().err


def test_parse_skill_warns_on_non_string_entry(tmp_path, capsys):
    """Defensive: a YAML quirk that turns an entry into a dict (e.g.
    `mcp:` without quotes) shouldn't crash. Warn + skip the entry."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\ncapabilities: [mcp:]\n---\nbody",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ()
    assert "must be a string" in capsys.readouterr().err


def test_parse_skill_handles_non_list_capabilities(tmp_path, capsys):
    """Defensive: capabilities being a non-list (e.g. string from a
    poorly-converted YAML) shouldn't crash — warn and treat as empty."""
    skill_dir = tmp_path / "x"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        "---\nname: x\ndescription: t\ncapabilities: shell\n---\nbody",
    )
    spec = parse_skill(skill_dir)
    assert spec.capabilities == ()
    assert "must be a list" in capsys.readouterr().err


def test_bundled_skills_declare_capabilities():
    """All bundled skills should now have capabilities declared.
    Catches regressions where a new bundled skill is added without
    annotating its capabilities."""
    from pathlib import Path as _P

    from tmuxllm.skills import discover_skills as _disc

    bundled_root = _P(__file__).parent.parent / "src" / "tmuxllm" / "skills"
    skills = _disc([bundled_root])
    missing = [s.name for s in skills if not s.capabilities]
    assert missing == [], f"bundled skills missing capabilities: {missing}"


def test_discover_skills_deeply_nested_namespaces(tmp_path):
    """Multi-level namespacing: `email/clients/mutt/send` is reachable."""
    leaf = tmp_path / "email" / "clients" / "mutt" / "send"
    leaf.mkdir(parents=True)
    (leaf / "SKILL.md").write_text(
        "---\nname: email/clients/mutt/send\ndescription: t\n---",
    )
    skills = discover_skills([tmp_path])
    assert {s.name for s in skills} == {"email/clients/mutt/send"}
