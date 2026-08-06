"""tmuxllm-shell — CLI equivalent of the MCP shell_* tools.

Positioning check: each test drives the CLI exactly as a model-consumer
would — parse stdout as JSON, check the exit code, use the session_id
from one call in the next. The CLI must stay stateless across
invocations (tmux server IS the state), so test methods issue separate
main() calls even for logically-related operations.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tmuxllm.cli_shell import _SESSION_PREFIX, main

pytestmark = pytest.mark.tmux


@pytest.fixture(autouse=True)
def _require_tmux():
    """Skip if no tmux — matches the @pytest.mark.tmux marker's intent."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")


def _run_cli(argv: list[str], capsys: pytest.CaptureFixture) -> tuple[int, dict | list, str]:
    """Invoke main() with argv; return (exit_code, parsed_json, stderr)."""
    code = main(argv)
    captured = capsys.readouterr()
    parsed: dict | list
    try:
        parsed = json.loads(captured.out) if captured.out.strip() else {}
    except json.JSONDecodeError:
        parsed = {"__raw__": captured.out}
    return code, parsed, captured.err


@pytest.fixture
def started_session(capsys: pytest.CaptureFixture):
    """Start a session, yield its id, tear it down afterward.

    Uses main() directly rather than subprocess so we inherit short_tmp
    semantics aren't needed — the CLI's tmux socket path is under /tmp
    which is already short-path-safe.
    """
    code, out, _err = _run_cli(["start"], capsys)
    assert code == 0, f"start failed: {out}"
    assert isinstance(out, dict)
    sid = out["session_id"]
    try:
        yield sid
    finally:
        # Ignore the JSON output — we just want cleanup.
        main(["end", sid])
        capsys.readouterr()  # drain captured output


def test_start_returns_session_id_with_expected_prefix(capsys):
    """start must emit exactly one JSON line with a session_id matching
    our prefix. Agents will parse this one line — leading/trailing noise
    breaks every consumer."""
    code, out, _err = _run_cli(["start"], capsys)
    try:
        assert code == 0
        assert isinstance(out, dict)
        assert out["session_id"].startswith(_SESSION_PREFIX)
    finally:
        main(["end", out["session_id"]])
        capsys.readouterr()


def test_run_returns_stdout_and_zero_exit_code(started_session, capsys):
    """Happy path: `echo hello` → status=settled, exit_code=0, stdout
    contains the echo. The sentinel bookkeeping must be stripped."""
    code, out, _err = _run_cli(
        ["run", started_session, "echo hello", "--timeout", "10"],
        capsys,
    )
    assert code == 0
    assert out["status"] == "settled"
    assert out["exit_code"] == 0
    assert "hello" in out["stdout"]
    assert "__TMUXLLM_EXIT_" not in out["stdout"]


def test_run_captures_nonzero_exit_code(started_session, capsys):
    """`false` → exit_code=1. Proves the sentinel extraction works on
    the non-zero path too (not just the implicit happy path)."""
    code, out, _err = _run_cli(
        ["run", started_session, "false", "--timeout", "10"],
        capsys,
    )
    assert code == 0
    assert out["exit_code"] == 1
    assert out["status"] == "settled"


def test_run_timeout_surfaces_status_not_exception(started_session, capsys):
    """A long command past --timeout must return status=timeout with
    exit_code=null, NOT raise. Consumer needs a structured signal so it
    can decide to wait longer or SIGINT."""
    code, out, _err = _run_cli(
        ["run", started_session, "sleep 5", "--timeout", "0.8"],
        capsys,
    )
    assert code == 0
    assert out["status"] == "timeout"
    assert out["exit_code"] is None


def test_run_state_persists_across_calls(started_session, capsys):
    """The main win over a generic shell-exec tool: cwd persists. `cd /tmp`
    in one call must be visible to `pwd` in the next. If this breaks, the
    whole premise of the CLI (stateful session) is broken."""
    code1, _out1, _ = _run_cli(
        ["run", started_session, "cd /tmp && echo step1-ok", "--timeout", "10"],
        capsys,
    )
    assert code1 == 0
    code2, out2, _ = _run_cli(
        ["run", started_session, "pwd", "--timeout", "10"],
        capsys,
    )
    assert code2 == 0
    assert "/tmp" in out2["stdout"]


def test_send_text_and_send_key_manual_flow(started_session, capsys):
    """Primitives: send-text + send-key + observe. Exercises the path a
    model-consumer would use to answer a prompt (send-text the password,
    send-key Enter)."""
    code, _out, _ = _run_cli(
        ["send-text", started_session, "echo via-primitives"],
        capsys,
    )
    assert code == 0
    code, _out, _ = _run_cli(["send-key", started_session, "Enter"], capsys)
    assert code == 0
    # Give it a beat to execute — observe once, check scrollback.
    code, _out, _ = _run_cli(
        ["wait", started_session, "--timeout", "3", "--settle-ms", "200"],
        capsys,
    )
    assert code == 0
    code, out, _ = _run_cli(["observe", started_session], capsys)
    assert code == 0
    assert "via-primitives" in out["scrollback"]


def test_send_key_rejects_unknown_key(started_session, capsys):
    """Unknown key name must fail with exit=1 and NOT send anything. Guards
    against a typo in a model's output reaching tmux send-keys."""
    code, _out, err = _run_cli(
        ["send-key", started_session, "DefinitelyNotAKey"],
        capsys,
    )
    assert code == 1
    assert "unknown key" in err.lower()


def test_list_includes_started_session(started_session, capsys):
    """list must surface the session we just started. Without this the
    `attach` / debugging flow has no discovery path."""
    code, out, _ = _run_cli(["list"], capsys)
    assert code == 0
    assert isinstance(out, list)
    ids = [row["session_id"] for row in out]
    assert started_session in ids


def test_end_is_idempotent(capsys):
    """Double-end must return ok both times. Retry-safe cleanup is the
    whole reason the MCP contract is idempotent; the CLI must match."""
    code, start_out, _ = _run_cli(["start"], capsys)
    assert code == 0
    sid = start_out["session_id"]

    code1, out1, _ = _run_cli(["end", sid], capsys)
    assert code1 == 0
    assert out1 == {"ok": True}

    code2, out2, _ = _run_cli(["end", sid], capsys)
    assert code2 == 0
    assert out2 == {"ok": True}


def test_unknown_session_fails_with_actionable_error(capsys):
    """Calling `run` on a nonexistent session must exit 1 with a clear
    message on stderr (not a cryptic tmux error). Models will see this
    and need to know to start a new session."""
    code, _out, err = _run_cli(
        ["run", f"{_SESSION_PREFIX}nonexistent", "echo x"],
        capsys,
    )
    assert code == 1
    assert "unknown session" in err.lower()


def test_run_with_no_exit_code_still_returns_settled(started_session, capsys):
    """--no-exit-code disables the sentinel trailer (for use inside a
    REPL). The quiet-window fallback must still settle on a short
    command so the CLI doesn't hang until --timeout."""
    code, out, _ = _run_cli(
        [
            "run",
            started_session,
            "echo replless",
            "--no-exit-code",
            "--timeout",
            "5",
            "--settle-ms",
            "200",
        ],
        capsys,
    )
    assert code == 0
    assert out["status"] == "settled"
    assert out["exit_code"] is None  # never captured, by design
    assert "replless" in out["stdout"]


def test_cli_invoked_as_subprocess_emits_valid_json_line(tmp_path):
    """End-to-end: invoke the CLI via `python -m tmuxllm.cli_shell` to
    verify the packaged entry point, not just in-process main(). Proves
    a real model-consumer running the CLI as a subprocess will get a
    parseable single-line JSON response."""
    env = {
        "PATH": "/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin",
        "PYTHONPATH": str(Path(__file__).parent.parent / "src"),
    }
    result = subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli_shell", "start"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    out = json.loads(result.stdout)
    sid = out["session_id"]
    # Clean up.
    subprocess.run(
        [sys.executable, "-m", "tmuxllm.cli_shell", "end", sid],
        check=False,
        capture_output=True,
        env=env,
    )
