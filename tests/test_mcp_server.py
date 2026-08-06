"""MCP server wiring — the thin layer over ShellSession.

These tests only validate that the server module imports, registers the
expected tool set, and routes tool calls through to ShellSession without
extra translation bugs. End-to-end ShellSession behaviour is exercised by
test_shell_session.py; duplicating that coverage here would be redundant.

Skip cleanly if the optional `mcp` dep isn't installed — the MCP server
is an optional extra, not a core dependency.
"""

from __future__ import annotations

import pytest

mcp = pytest.importorskip("mcp", reason="mcp extra not installed")


async def test_mcp_server_registers_expected_tools():
    """Every tool the SKILL.md documents must be registered on the FastMCP
    app — otherwise the skill will advertise capabilities the server doesn't
    actually provide and the host will surface ToolNotFound errors to the
    user.

    `run_task` is the delegation tool (one goal → tmuxllm's internal
    reasoner does the work → summary back). The shell_* tools are
    primitives for the rare cases where the calling agent wants fine
    control instead."""
    from tmuxllm.mcp_server import mcp as mcp_app

    tools = await mcp_app.list_tools()
    names = {t.name for t in tools}
    assert names == {
        "run_task",
        "shell_start",
        "shell_run",
        "shell_send_text",
        "shell_send_key",
        "shell_send_signal",
        "shell_observe",
        "shell_wait",
        "shell_end",
    }


async def test_mcp_shell_run_routes_through_session_registry(short_tmp, monkeypatch):
    """The @mcp.tool() handlers must pull from the module-level session
    registry populated by shell_start. This guards against a refactor that
    splits the registry per-request (which would break the
    start→run→run→end flow every agent actually uses)."""
    # Route ShellSession's hook-socket dir to short_tmp to dodge macOS
    # SUN_PATH issues. Hook into the factory to swap the default.
    from tmuxllm import mcp_server
    from tmuxllm.shell_session import ShellSession

    original_create = ShellSession.create

    async def _short_create(**kwargs):
        kwargs.setdefault("agent_sock_dir", short_tmp)
        return await original_create(**kwargs)

    monkeypatch.setattr(ShellSession, "create", classmethod(lambda cls, **kw: _short_create(**kw)))

    start = await mcp_server.shell_start()
    sid = start["session_id"]
    try:
        run = await mcp_server.shell_run(
            session_id=sid,
            command="echo mcp-smoke",
            timeout_s=10.0,
        )
        assert run["status"] == "settled"
        assert run["exit_code"] == 0
        assert "mcp-smoke" in run["stdout"]
    finally:
        await mcp_server.shell_end(session_id=sid)


async def test_mcp_unknown_session_id_raises_valueerror():
    """Unknown session_id → ValueError with the id in the message. MCP
    will translate that into a tool error visible to the agent; the id in
    the message is what makes the failure actionable ("retry shell_start")
    rather than a bare 'unknown session'."""
    from tmuxllm import mcp_server

    with pytest.raises(ValueError, match="unknown session_id"):
        await mcp_server.shell_run(session_id="nonexistent", command="echo x")


async def test_mcp_shell_end_is_tolerant_of_unknown_session():
    """shell_end MUST NOT raise on an unknown id — transport retry
    semantics can deliver it twice. The contract is 'after this returns,
    the id is not active'; it's already not active on the second call."""
    from tmuxllm import mcp_server

    result = await mcp_server.shell_end(session_id="nonexistent")
    assert result == {"ok": True}
