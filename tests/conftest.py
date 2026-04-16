import contextlib
import os
import shutil
import subprocess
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
    """Returns the pane id of the first pane in the test server's session."""
    out = subprocess.check_output(
        ["tmux", "-L", tmux_server, "display-message", "-p", "-t", "t", "#{pane_id}"]
    )
    return out.decode().strip()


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
