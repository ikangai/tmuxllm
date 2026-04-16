import shutil
import subprocess
import uuid
from collections.abc import Iterator

import pytest


@pytest.fixture
def tmux_server(tmp_path) -> Iterator[str]:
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


@pytest.fixture
def pane_id(tmux_server: str) -> str:
    """Returns the pane id of the first pane in the test server's session."""
    out = subprocess.check_output(
        ["tmux", "-L", tmux_server, "display-message", "-p", "-t", "t", "#{pane_id}"]
    )
    return out.decode().strip()
