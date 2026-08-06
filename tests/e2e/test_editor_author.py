"""End-to-end: two concurrent tmuxllm agents (author + editor) coordinating
via FIFO + files. Asserts both agents reach `done(success)` and the
manuscript file is non-empty — i.e. the IPC plumbing works.

This is the **minimum-viable handshake** version: one round, editor
approves unconditionally. The multi-round creative-iteration scenario
lives in `examples/editor-author/run.sh` as a runnable demo, not a
pytest e2e — convergence under arbitrary editorial feedback is too
non-deterministic for CI.

Demonstrates the multi-agent pattern from CLAUDE.md §"Multi-agent IPC
patterns": shared files for the artifact, two named pipes for turn
signals, two isolated tmux servers (one per agent — `set-hook -t pane`
is session-scoped, so co-located agents would clobber each other's
trigger sockets).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tmuxllm.agent import AgentConfig, run_agent
from tmuxllm.providers import load_profile, resolve_profile

pytestmark = [pytest.mark.e2e, pytest.mark.tmux]

# Profile is configurable so the same test runs against Anthropic-direct or
# OpenRouter (or any other bundled profile). The required API key env var is
# read off the resolved profile rather than hard-coded — `claude-opus` needs
# ANTHROPIC_API_KEY, `openrouter-*` needs OPENROUTER_API_KEY, etc. Falls back
# to ANTHROPIC_API_KEY when the profile leaves `api_key_env` unset, matching
# `agent.run_agent`'s own fallback (agent.py:136).
_PROFILE = os.environ.get("TMUXLLM_PROFILE", "claude-opus")
_REQUIRED_API_KEY_ENV = load_profile(resolve_profile(_PROFILE)).api_key_env or "ANTHROPIC_API_KEY"


def _spawn_isolated_tmux() -> tuple[str, str]:
    """Start a dedicated tmux server with one pane. Returns (socket, pane).

    Mirrors `cli._spawn_session` so each agent gets the same pane geometry
    it would in production.
    """
    socket = f"tmuxllm-eda-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "tmux",
            "-L",
            socket,
            "-f",
            "/dev/null",
            "new-session",
            "-d",
            "-s",
            "t",
            "-x",
            "120",
            "-y",
            "30",
        ],
        check=True,
    )
    pane = (
        subprocess.check_output(
            ["tmux", "-L", socket, "display-message", "-p", "-t", "t", "#{pane_id}"],
        )
        .decode()
        .strip()
    )
    return socket, pane


def _teardown_tmux(socket: str) -> None:
    subprocess.run(["tmux", "-L", socket, "kill-server"], check=False)
    sock_path = Path(f"/tmp/tmux-{os.getuid()}/{socket}")
    with contextlib.suppress(FileNotFoundError):
        sock_path.unlink()


@contextlib.contextmanager
def _two_isolated_tmux_servers() -> Iterator[tuple[tuple[str, str], tuple[str, str]]]:
    """Yield ((socket_a, pane_a), (socket_b, pane_b)). Tear both down on exit."""
    sock_a, pane_a = _spawn_isolated_tmux()
    try:
        sock_b, pane_b = _spawn_isolated_tmux()
    except Exception:
        _teardown_tmux(sock_a)
        raise
    try:
        yield (sock_a, pane_a), (sock_b, pane_b)
    finally:
        _teardown_tmux(sock_a)
        _teardown_tmux(sock_b)


def _author_goal(ws: Path, topic: str) -> str:
    return (
        f"You are an AUTHOR. Workspace: {ws}\n"
        f"\n"
        f"Do this once, then call done — DO NOT iterate or revise:\n"
        f"  1. Write a 3-sentence paragraph about: {topic} to {ws}/manuscript.md.\n"
        f"     Use a heredoc, e.g. cat > {ws}/manuscript.md <<'END' / paragraph / END.\n"
        f"  2. Signal the editor: echo ready > {ws}/au2ed\n"
        f"     This may block briefly while the editor connects to the FIFO; that\n"
        f"     is normal — call the wait tool while it blocks.\n"
        f"  3. Read the editor's verdict: cat {ws}/ed2au\n"
        f"     This blocks until the editor writes; that is normal — call wait.\n"
        f"  4. Call done(exit_status='success', summary='manuscript delivered').\n"
        f"     Do this regardless of what the editor's verdict says — even if it\n"
        f"     suggests revisions, you do not iterate in this scenario.\n"
    )


def _editor_goal(ws: Path, topic: str) -> str:
    return (
        f"You are an EDITOR. Workspace: {ws}\n"
        f"\n"
        f"Do this once, then call done — DO NOT iterate or evaluate quality:\n"
        f"  1. Wait for the author's signal: cat {ws}/au2ed\n"
        f"     This blocks until the author writes; that is normal — call wait.\n"
        f"  2. Read the draft: cat {ws}/manuscript.md\n"
        f"  3. Approve the draft unconditionally for this scenario:\n"
        f"     echo APPROVED > {ws}/ed2au\n"
        f"     This may block briefly while the author reads from the FIFO; that\n"
        f"     is normal — call wait.\n"
        f"  4. Call done(exit_status='success', summary='approved').\n"
    )


def _decision_summary(log_path: Path, n: int = 12) -> str:
    """Compact textual summary of the last `n` Reasoner decisions in a
    SessionLogger JSONL file. Used in failure messages to make timeouts
    actionable rather than opaque."""
    if not log_path.exists():
        return f"(no log at {log_path})"
    decisions: list[str] = []
    for line in log_path.read_text().splitlines():
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if r.get("type") != "decision":
            continue
        tc = r.get("data", {}).get("tool_call", {})
        name = tc.get("name", "?")
        args = dict(tc.get("args", {}))
        # Truncate long send_text payloads so the failure message stays readable.
        for k, v in list(args.items()):
            if isinstance(v, str) and len(v) > 80:
                args[k] = v[:77] + "..."
        decisions.append(f"  {name}({args})")
    if not decisions:
        return "(no decisions logged)"
    return f"{len(decisions)} decisions; last {min(n, len(decisions))}:\n" + "\n".join(
        decisions[-n:]
    )


@pytest.mark.skipif(
    not os.environ.get(_REQUIRED_API_KEY_ENV),
    reason=f"no {_REQUIRED_API_KEY_ENV} (required by profile {_PROFILE!r})",
)
async def test_e2e_editor_author_converges(short_tmp):
    """Two concurrent run_agent loops complete a one-round IPC handshake:
    author writes manuscript + signals; editor reads + approves; both call
    done(success). Asserts the manuscript ended up non-empty.

    Hangs are bounded by `asyncio.wait_for(timeout=450)`. On timeout or
    non-success, the failure message dumps the last N decisions per agent
    from the per-agent SessionLogger JSONL — so a flake or genuine bug is
    actionable rather than opaque.
    """
    ws = short_tmp / "scenario"
    ws.mkdir()
    os.mkfifo(ws / "au2ed")
    os.mkfifo(ws / "ed2au")
    (ws / "manuscript.md").touch()
    (ws / "feedback.md").touch()

    topic = "the role of named pipes in coordinating Unix processes"
    log_a = short_tmp / "author.jsonl"
    log_e = short_tmp / "editor.jsonl"

    with _two_isolated_tmux_servers() as ((sock_a, pane_a), (sock_e, pane_e)):
        cfg_author = AgentConfig(
            pane=pane_a,
            socket_path=str(short_tmp / "author.sock"),
            goal=_author_goal(ws, topic),
            profile_path=_PROFILE,
            tmux_socket=sock_a,
            session_log_path=log_a,
        )
        cfg_editor = AgentConfig(
            pane=pane_e,
            socket_path=str(short_tmp / "editor.sock"),
            goal=_editor_goal(ws, topic),
            profile_path=_PROFILE,
            tmux_socket=sock_e,
            session_log_path=log_e,
        )

        # 7.5 min — single-round handshake should complete in well under
        # 2 minutes on sonnet; budget headroom for slow provider responses
        # and the FIFO open() rendezvous which serialises the two agents.
        try:
            author_result, editor_result = await asyncio.wait_for(
                asyncio.gather(run_agent(cfg_author), run_agent(cfg_editor)),
                timeout=450.0,
            )
        except TimeoutError:
            pytest.fail(
                "agents did not converge within 450s.\n"
                f"AUTHOR {_decision_summary(log_a)}\n"
                f"EDITOR {_decision_summary(log_e)}\n"
                f"manuscript ({(ws / 'manuscript.md').stat().st_size}B): "
                f"{(ws / 'manuscript.md').read_text()[:500]!r}\n"
                f"feedback ({(ws / 'feedback.md').stat().st_size}B): "
                f"{(ws / 'feedback.md').read_text()[:500]!r}",
            )

    if author_result.status != "success" or editor_result.status != "success":
        pytest.fail(
            "agents did not both reach done(success).\n"
            f"AUTHOR result: {author_result!r}\n"
            f"AUTHOR {_decision_summary(log_a)}\n"
            f"EDITOR result: {editor_result!r}\n"
            f"EDITOR {_decision_summary(log_e)}\n"
            f"manuscript ({(ws / 'manuscript.md').stat().st_size}B): "
            f"{(ws / 'manuscript.md').read_text()[:500]!r}",
        )

    manuscript = (ws / "manuscript.md").read_text().strip()
    assert manuscript, "expected non-empty manuscript after agents converged"
    # Sanity floor — a 3-sentence paragraph is comfortably > 80 chars.
    # Catches the degenerate case where the author wrote "ok" and bailed.
    assert len(manuscript) >= 80, (
        f"manuscript suspiciously short ({len(manuscript)} chars): {manuscript!r}"
    )
