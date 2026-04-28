import contextlib
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture
def tmux_server() -> Iterator[str]:
    """Ephemeral tmux server on a unique socket. Yields the socket name."""
    if shutil.which("tmux") is None:
        pytest.skip("tmux not installed")
    socket = f"tmuxllm-test-{uuid.uuid4().hex[:8]}"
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
            "80",
            "-y",
            "24",
        ],
        check=True,
    )
    try:
        yield socket
    finally:
        subprocess.run(["tmux", "-L", socket, "kill-server"], check=False)
        # tmux's kill-server doesn't always unlink the socket file on macOS.
        sock_path = Path(f"/tmp/tmux-{os.getuid()}/{socket}")
        with contextlib.suppress(FileNotFoundError):
            sock_path.unlink()


@pytest.fixture
def pane_id(tmux_server: str) -> str:
    """Returns the pane id of the first pane in the test server's session.

    Waits for the pane's interactive shell to reach a prompt before yielding —
    on machines where zsh/bash startup takes >1s (typical macOS with a heavy
    rc), tests that fire `send-keys` and poll for an effect within a 2s
    deadline race the shell init and lose. The probe types a `:` no-op and
    a unique echo, then polls capture-pane until the echoed value lands;
    that's a reliable "the shell is reading from the tty" signal.
    """
    out = subprocess.check_output(
        ["tmux", "-L", tmux_server, "display-message", "-p", "-t", "t", "#{pane_id}"]
    )
    pane = out.decode().strip()

    sentinel = f"TMUXLLM_READY_{uuid.uuid4().hex[:8]}"
    subprocess.run(
        ["tmux", "-L", tmux_server, "send-keys", "-t", pane, f"echo {sentinel}", "Enter"],
        check=True,
    )
    deadline = time.time() + 5.0
    while time.time() < deadline:
        cap = subprocess.check_output(
            ["tmux", "-L", tmux_server, "capture-pane", "-p", "-t", pane],
        ).decode()
        # Accept the bare sentinel echoed by the shell (the line where bash
        # printed the value). Reject the command-echo line — it contains the
        # literal `echo {sentinel}` text the user typed, which appears even
        # before the shell has executed anything.
        if any(line.strip() == sentinel for line in cap.splitlines()):
            return pane
        time.sleep(0.05)
    pytest.fail(f"shell in pane {pane} did not reach prompt within 5s")
    return pane  # unreachable, keeps mypy happy


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    """
    A short-path tmp dir for AF_UNIX sockets.

    pytest's tmp_path lives under /private/var/folders/... which is ~130 chars
    on macOS — over the AF_UNIX SUN_PATH limit of 104.
    """
    d = Path(f"/tmp/tmuxllm-test-{uuid.uuid4().hex[:8]}")
    d.mkdir(parents=True, exist_ok=False)
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)
