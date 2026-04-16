# Phase 0 MVP Implementation Plan — `tmuxllm`

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Prove the observation-loop end-to-end on a single Anthropic provider. The agent must drive `npm install && npm test` in a real pane, observe output, and report success or failure on both the happy path and a deliberately broken project.

**Architecture:** Single Python process, asyncio event loop, five modules (Sensor, Classifier, State, Reasoner, Dispatcher) sharing one `AgentState` object. See `docs/plans/2026-04-16-tmux-llm-observation-loop-design.md` for the full design; every task below traces back to a numbered section there.

**Tech Stack:** Python 3.12, asyncio, LiteLLM, PyYAML, pytest + pytest-asyncio, ruff, tmux ≥ 3.2, a POSIX shell + `socat` for the hook bridge.

**Out of scope for Phase 0:** multi-pane, OpenRouter / Ollama, Haiku summariser fallback, diff-compressed snapshots, prompt-cache tuning, daemon topology, structured replay. Those are Phase 1+ per the design doc §8.

---

## Milestone map

| M | Milestone | Ships |
|---|---|---|
| M0 | Project scaffold | Runnable skeleton, first green test, first commit |
| M1 | Events + tmux primitives | `Event` dataclass, `tmux.py` wrappers, pane fixture |
| M2 | AgentState | Event log, epoch CAS, interrupt flag |
| M3 | Classifier + regex | Tier/kind assignment, curated pattern matcher |
| M4 | Sensor | Unix socket listener, `agent-trigger` shell script, polling loop |
| M5 | Event pipeline smoke | Sensor → Classifier → State in one asyncio task group |
| M6 | Compactor | Deterministic span-based summariser |
| M7 | Payload builder | Rich 3-layer payload dict for the LLM |
| M8 | Provider + LLM | Capability profile loader, LiteLLM wrapper, `FakeLLM` test double |
| M9 | Reasoner (sync) | One call per event, no gates, no cancellation |
| M10 | Gates + cancellation | (α) settling, (γ) keep-watching via `observe`, HTTP-abort |
| M11 | Dispatcher | Epoch CAS, `send_keys` / `send_signal` / `wait` / `done` translators |
| M12 | CLI + E2E | `tmuxllm run` entrypoint, two E2E tests against real Anthropic |

Each milestone below is broken into bite-sized TDD tasks. Unless stated otherwise: write the failing test first, run it and confirm it fails, implement the minimum code, run and confirm green, commit.

---

## M0 — Project scaffold

**Goal:** Green `pytest` with zero tests, package importable, ruff clean, first commit landed.

### Task 0.1 — `git init` and first commit of the design + CLAUDE.md

**Files:**
- Run: `git init`, then `git add CLAUDE.md docs/plans/2026-04-16-tmux-llm-observation-loop-design.md`

**Step 1:** Init repo.

```
cd /Users/martintreiber/Documents/Development/tmux
git init -b main
```

**Step 2:** Stage and commit.

```
git add CLAUDE.md docs/plans/2026-04-16-tmux-llm-observation-loop-design.md
git commit -m "docs: initial design and behavioural guidelines"
```

**Step 3:** Verify: `git log --oneline` shows one commit.

### Task 0.2 — `pyproject.toml`

**Files:**
- Create: `pyproject.toml`
- Create: `.gitignore`
- Create: `src/tmuxllm/__init__.py` (empty except `__version__ = "0.0.0"`)
- Create: `tests/__init__.py` (empty)
- Create: `tests/conftest.py` (empty)

**Step 1:** Write `pyproject.toml`:

```toml
[project]
name = "tmuxllm"
version = "0.0.0"
requires-python = ">=3.12"
dependencies = [
    "litellm>=1.40",
    "pyyaml>=6.0",
]

[project.optional-dependencies]
dev = [
    "pytest>=8",
    "pytest-asyncio>=0.23",
    "ruff>=0.5",
]

[project.scripts]
tmuxllm = "tmuxllm.cli:main"

[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[tool.setuptools.packages.find]
where = ["src"]

[tool.pytest.ini_options]
asyncio_mode = "auto"
testpaths = ["tests"]
markers = [
    "e2e: real external services (Anthropic, tmux)",
    "tmux: requires a tmux binary",
]

[tool.ruff]
line-length = 100
target-version = "py312"

[tool.ruff.lint]
select = ["E", "F", "W", "I", "B", "UP", "ASYNC"]
```

**Step 2:** Write `.gitignore`:

```
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
*.egg-info/
dist/
build/
.venv/
~/.tmuxllm/
.tmuxllm-test-*/
```

**Step 3:** Create empty module + test tree.

**Step 4:** Install: `pip install -e '.[dev]'`. Verify: `python -c "import tmuxllm; print(tmuxllm.__version__)"` → `0.0.0`.

**Step 5:** Run `pytest`. Expected: `no tests ran`, exit 0 (with `asyncio_mode=auto`) or `5` (no tests); either way, not a crash.

**Step 6:** Run `ruff check .`. Expected: clean.

**Step 7:** Commit.

```
git add pyproject.toml .gitignore src/tmuxllm/__init__.py tests/__init__.py tests/conftest.py
git commit -m "chore: project scaffold (python package, pytest, ruff)"
```

### Task 0.3 — Sanity test so CI has something green

**Files:** Create `tests/test_sanity.py`.

```python
from tmuxllm import __version__

def test_package_importable():
    assert __version__ == "0.0.0"
```

Run `pytest -v`. Expected: 1 passed. Commit:

```
git add tests/test_sanity.py
git commit -m "test: import sanity"
```

---

## M1 — Events + tmux primitives

**Goal:** `Event` dataclass, classification enums, and a thin wrapper around `tmux` shell calls. Tests use a real tmux server on a unique socket.

### Task 1.1 — `Event` dataclass and enums

**Files:**
- Create: `src/tmuxllm/events.py`
- Create: `tests/test_events.py`

**Step 1 — failing test** (`tests/test_events.py`):

```python
from tmuxllm.events import Event, Tier, Kind

def test_event_basic_construction():
    ev = Event(ts=1.0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={})
    assert ev.tier is Tier.HIGH
    assert ev.kind is Kind.PROMPT_READY

def test_event_ordering_by_ts():
    a = Event(ts=1.0, tier=Tier.LOW, kind=Kind.ACTIVITY, payload={})
    b = Event(ts=2.0, tier=Tier.LOW, kind=Kind.ACTIVITY, payload={})
    assert sorted([b, a]) == [a, b]
```

**Step 2:** Confirm fail with `ModuleNotFoundError`.

**Step 3 — implementation** (`src/tmuxllm/events.py`):

```python
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class Tier(Enum):
    HIGH = "high"
    LOW = "low"
    NOISE = "noise"


class Kind(Enum):
    ACTIVITY = "activity"            # raw alert-activity
    SILENCE = "silence"              # alert-silence (armed settling gate)
    BELL = "bell"                    # alert-bell
    CMD_CHANGE = "cmd_change"        # pane_current_command changed
    PROMPT_READY = "prompt_ready"    # tpgid == shell.pid
    TOOL_STARTED = "tool_started"    # tpgid != shell.pid
    MODE_CHANGE = "mode_change"      # tty mode (raw/cooked) changed
    PATTERN_MATCH = "pattern_match"  # curated regex hit
    PANE_DEAD = "pane_dead"          # pane closed


@dataclass(order=True)
class Event:
    ts: float
    tier: Tier = field(compare=False)
    kind: Kind = field(compare=False)
    payload: dict[str, Any] = field(compare=False, default_factory=dict)
```

**Step 4:** Run `pytest tests/test_events.py -v`. Expected: 2 passed.

**Step 5 — commit:**

```
git add src/tmuxllm/events.py tests/test_events.py
git commit -m "feat(events): Event dataclass with Tier/Kind enums"
```

### Task 1.2 — tmux wrapper: `capture_pane` and `display_message`

**Files:**
- Create: `src/tmuxllm/tmux.py`
- Create: `tests/conftest.py` (update with tmux fixture)
- Create: `tests/test_tmux.py`

**Step 1 — add tmux fixture to `tests/conftest.py`:**

```python
import os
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
        ["tmux", "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "t", "-x", "80", "-y", "24"],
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
```

**Step 2 — failing test** (`tests/test_tmux.py`):

```python
import pytest
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_capture_pane_returns_text(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    text = await t.capture_pane(pane_id)
    assert isinstance(text, str)

async def test_display_message_current_command(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    cmd = await t.current_command(pane_id)
    # Fresh session runs the user's default shell.
    assert cmd  # non-empty string
```

**Step 3:** Run, confirm `ModuleNotFoundError`.

**Step 4 — implementation** (`src/tmuxllm/tmux.py`):

```python
from __future__ import annotations

import asyncio
from dataclasses import dataclass


@dataclass
class TmuxClient:
    socket: str | None = None  # None → default tmux socket

    def _argv(self, *args: str) -> list[str]:
        base = ["tmux"]
        if self.socket:
            base += ["-L", self.socket]
        return base + list(args)

    async def _run(self, *args: str) -> str:
        proc = await asyncio.create_subprocess_exec(
            *self._argv(*args),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"tmux {args!r} failed: {err.decode()}")
        return out.decode()

    async def capture_pane(self, pane: str, *, scrollback: int = 0, ansi: bool = False) -> str:
        args = ["capture-pane", "-p", "-t", pane]
        if ansi:
            args.append("-e")
        if scrollback:
            args += ["-S", f"-{scrollback}"]
        return await self._run(*args)

    async def current_command(self, pane: str) -> str:
        return (await self._run("display-message", "-p", "-t", pane, "#{pane_current_command}")).strip()

    async def pane_pid(self, pane: str) -> int:
        return int((await self._run("display-message", "-p", "-t", pane, "#{pane_pid}")).strip())

    async def pane_tty(self, pane: str) -> str:
        return (await self._run("display-message", "-p", "-t", pane, "#{pane_tty}")).strip()
```

**Step 5:** Run `pytest -m tmux tests/test_tmux.py -v`. Expected: 2 passed.

**Step 6 — commit:**

```
git add src/tmuxllm/tmux.py tests/conftest.py tests/test_tmux.py
git commit -m "feat(tmux): TmuxClient wrapper + tmux_server fixture"
```

### Task 1.3 — tmux wrapper: `send_keys`, `set_hook`, `pipe_pane`

**Files:** Extend `src/tmuxllm/tmux.py` and `tests/test_tmux.py`.

**Step 1 — failing test:**

```python
async def test_send_keys_literal(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, "echo hello")
    await t.send_enter(pane_id)
    # Give the shell time to run + render.
    import asyncio; await asyncio.sleep(0.3)
    text = await t.capture_pane(pane_id)
    assert "hello" in text
```

**Step 2:** Run, fail.

**Step 3 — implement** (add to `TmuxClient`):

```python
    async def send_keys(self, pane: str, text: str) -> None:
        await self._run("send-keys", "-l", "-t", pane, text)

    async def send_enter(self, pane: str) -> None:
        await self._run("send-keys", "-t", pane, "Enter")

    async def send_named_key(self, pane: str, key: str) -> None:
        await self._run("send-keys", "-t", pane, key)

    async def set_hook(self, pane: str, hook: str, command: str) -> None:
        await self._run("set-hook", "-t", pane, hook, command)

    async def set_option(self, pane: str, option: str, value: str) -> None:
        await self._run("set-option", "-t", pane, option, value)

    async def pipe_pane(self, pane: str, shell_cmd: str) -> None:
        await self._run("pipe-pane", "-o", "-t", pane, shell_cmd)
```

**Step 4:** Run `pytest -m tmux -v`. Expected: all pass.

**Step 5 — commit:**

```
git commit -am "feat(tmux): send_keys/set_hook/pipe_pane"
```

---

## M2 — AgentState

**Goal:** In-memory shared state: event log (bounded deque), epoch counter (monotonic, bumped on HIGH-tier events), `asyncio.Event` interrupt flag, rolling summary string.

### Task 2.1 — Core state with bounded event log + epoch

**Files:**
- Create: `src/tmuxllm/state.py`
- Create: `tests/test_state.py`

**Step 1 — failing tests:**

```python
import asyncio
import pytest
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState


def mk(kind: Kind, tier: Tier = Tier.HIGH, ts: float = 0.0) -> Event:
    return Event(ts=ts, tier=tier, kind=kind, payload={})


def test_initial_epoch_is_zero():
    s = AgentState()
    assert s.epoch == 0

def test_high_tier_event_bumps_epoch():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.epoch == 1

def test_low_tier_event_does_not_bump_epoch():
    s = AgentState()
    s.push(mk(Kind.ACTIVITY, Tier.LOW))
    assert s.epoch == 0

def test_noise_tier_event_is_dropped():
    s = AgentState()
    s.push(mk(Kind.ACTIVITY, Tier.NOISE))
    assert len(s.recent_events()) == 0

def test_event_log_bounded():
    s = AgentState(max_events=3)
    for i in range(5):
        s.push(mk(Kind.ACTIVITY, Tier.LOW, ts=float(i)))
    assert [e.ts for e in s.recent_events()] == [2.0, 3.0, 4.0]

async def test_high_tier_sets_interrupt_flag():
    s = AgentState()
    assert not s.interrupt.is_set()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    assert s.interrupt.is_set()

async def test_clear_interrupt_does_not_roll_back_epoch():
    s = AgentState()
    s.push(mk(Kind.PROMPT_READY, Tier.HIGH))
    ep = s.epoch
    s.interrupt.clear()
    assert s.epoch == ep
```

**Step 2 — implement** (`src/tmuxllm/state.py`):

```python
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
from typing import Iterable

from .events import Event, Tier


@dataclass
class AgentState:
    max_events: int = 128
    rolling_summary: str = ""
    _log: deque[Event] = field(default_factory=deque)
    epoch: int = 0
    interrupt: asyncio.Event = field(default_factory=asyncio.Event)

    def push(self, ev: Event) -> None:
        if ev.tier is Tier.NOISE:
            return
        if len(self._log) >= self.max_events:
            self._log.popleft()
        self._log.append(ev)
        if ev.tier is Tier.HIGH:
            self.epoch += 1
            self.interrupt.set()

    def recent_events(self) -> list[Event]:
        return list(self._log)

    def evict_older_than(self, max_age_s: float, now: float) -> Iterable[Event]:
        evicted: list[Event] = []
        while self._log and (now - self._log[0].ts) > max_age_s:
            evicted.append(self._log.popleft())
        return evicted
```

**Step 3:** Run `pytest tests/test_state.py -v`. Expected: all green.

**Step 4 — commit:**

```
git commit -am "feat(state): AgentState with bounded log, epoch CAS, interrupt flag"
```

---

## M3 — Classifier

**Goal:** Given a raw pre-classified `Event` (just kind + payload), assign the correct tier. Also: regex pass over pane text returning `PATTERN_MATCH` events.

### Task 3.1 — Tier rules

**Files:**
- Create: `src/tmuxllm/classifier.py`
- Create: `tests/test_classifier.py`

**Step 1 — failing tests:**

```python
from tmuxllm.classifier import classify_tier
from tmuxllm.events import Kind, Tier

def test_prompt_ready_is_high():
    assert classify_tier(Kind.PROMPT_READY, {}) is Tier.HIGH

def test_silence_is_high():
    assert classify_tier(Kind.SILENCE, {}) is Tier.HIGH

def test_pattern_match_is_high():
    assert classify_tier(Kind.PATTERN_MATCH, {}) is Tier.HIGH

def test_activity_default_is_low():
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 5}) is Tier.LOW

def test_activity_high_rate_is_noise():
    assert classify_tier(Kind.ACTIVITY, {"rate_hz": 20}) is Tier.NOISE
```

**Step 2 — implement:**

```python
from .events import Kind, Tier

_HIGH = {
    Kind.CMD_CHANGE, Kind.PROMPT_READY, Kind.TOOL_STARTED, Kind.MODE_CHANGE,
    Kind.BELL, Kind.PATTERN_MATCH, Kind.SILENCE, Kind.PANE_DEAD,
}


def classify_tier(kind: Kind, payload: dict) -> Tier:
    if kind in _HIGH:
        return Tier.HIGH
    if kind is Kind.ACTIVITY:
        rate = payload.get("rate_hz", 0)
        if rate > 10:
            return Tier.NOISE
        return Tier.LOW
    return Tier.LOW
```

**Step 3:** Run, expect green. Commit.

### Task 3.2 — Regex pattern matcher

**Files:** Extend `src/tmuxllm/classifier.py` + `tests/test_classifier.py`.

**Step 1 — failing test:**

```python
from tmuxllm.classifier import PatternMatcher, DEFAULT_PATTERNS

def test_matcher_finds_password_prompt():
    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("please enter sudo Password: ")
    assert any(h.name == "password" for h in hits)

def test_matcher_finds_yn_prompt():
    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("Overwrite existing file? [y/N] ")
    assert any(h.name == "yn_prompt" for h in hits)

def test_matcher_no_false_match():
    m = PatternMatcher(DEFAULT_PATTERNS)
    assert m.scan("just some output") == []

def test_matcher_dedups_within_scan():
    m = PatternMatcher(DEFAULT_PATTERNS)
    hits = m.scan("error: x\nerror: y\nerror: z")
    error_hits = [h for h in hits if h.name == "error"]
    # Report count, not N separate events.
    assert len(error_hits) == 1
    assert error_hits[0].count == 3
```

**Step 2 — implement** (append to `classifier.py`):

```python
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Pattern:
    name: str
    regex: re.Pattern


@dataclass(frozen=True)
class PatternHit:
    name: str
    count: int
    sample: str


DEFAULT_PATTERNS: tuple[Pattern, ...] = (
    Pattern("password", re.compile(r"[Pp]assword:\s*$|[Pp]assword\s+for\s", re.MULTILINE)),
    Pattern("yn_prompt", re.compile(r"\[y/N\]|\[Y/n\]|\(y/n\)", re.IGNORECASE)),
    Pattern("gdb", re.compile(r"^\(gdb\)\s*$", re.MULTILINE)),
    Pattern("python_repl", re.compile(r"^>>>\s*$", re.MULTILINE)),
    Pattern("error", re.compile(r"\berror:\s", re.IGNORECASE)),
    Pattern("fatal", re.compile(r"\bfatal:\s", re.IGNORECASE)),
    Pattern("perm_denied", re.compile(r"[Pp]ermission denied")),
)


class PatternMatcher:
    def __init__(self, patterns: tuple[Pattern, ...]):
        self._patterns = patterns

    def scan(self, text: str) -> list[PatternHit]:
        hits: list[PatternHit] = []
        for p in self._patterns:
            matches = p.regex.findall(text)
            if matches:
                sample = text[max(0, text.find(str(matches[0])) - 20):].splitlines()[0][:120]
                hits.append(PatternHit(name=p.name, count=len(matches), sample=sample))
        return hits
```

**Step 3:** Run, expect green. Commit.

```
git commit -am "feat(classifier): tier rules + curated regex matcher"
```

---

## M4 — Sensor

**Goal:** One asyncio task that owns:
1. A Unix socket that receives lines from tmux hooks.
2. A 100 ms polling loop that derives `CMD_CHANGE` / `PROMPT_READY` / `TOOL_STARTED` from tmux metadata + `ps`.
3. A debounced regex pass over `capture-pane` output (10 Hz max).

Also: the `agent-trigger` shell script that tmux hooks invoke.

### Task 4.1 — `agent-trigger` shell script + installer

**Files:**
- Create: `src/tmuxllm/scripts/agent-trigger` (POSIX sh, executable)
- Create: `src/tmuxllm/installer.py` (writes hooks + pipe-pane for a pane)
- Create: `tests/test_installer.py`

The script must run in <5 ms. No Python.

**Step 1 — write the script** (`src/tmuxllm/scripts/agent-trigger`):

```sh
#!/bin/sh
# agent-trigger KIND PANE_ID — send "KIND PANE_ID\n" to the Unix socket.
# Invoked from tmux hooks; must complete in <5ms. Errors ignored.
: "${TMUXLLM_SOCKET:=$HOME/.tmuxllm/agent.sock}"
printf '%s %s\n' "$1" "$2" | socat -T0.05 - "UNIX-CONNECT:$TMUXLLM_SOCKET" 2>/dev/null || true
```

Mark executable: `chmod +x src/tmuxllm/scripts/agent-trigger`. Add to `pyproject.toml`:

```toml
[tool.setuptools.package-data]
tmuxllm = ["scripts/agent-trigger"]
```

**Step 2 — failing test** (`tests/test_installer.py`):

```python
import pytest
from tmuxllm.tmux import TmuxClient
from tmuxllm.installer import install_pane_hooks

pytestmark = pytest.mark.tmux

async def test_install_sets_monitor_options(tmux_server, pane_id, tmp_path):
    t = TmuxClient(socket=tmux_server)
    socket_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(socket_path))
    # Options stuck?
    out = await t._run("show-options", "-t", pane_id, "-p", "monitor-activity")
    assert "on" in out
```

**Step 3 — implement** (`src/tmuxllm/installer.py`):

```python
from __future__ import annotations

import importlib.resources
import os
from pathlib import Path

from .tmux import TmuxClient


def _agent_trigger_path() -> str:
    ref = importlib.resources.files("tmuxllm").joinpath("scripts/agent-trigger")
    return str(ref)


async def install_pane_hooks(t: TmuxClient, pane: str, *, socket_path: str) -> None:
    os.makedirs(Path(socket_path).parent, exist_ok=True)
    trigger = _agent_trigger_path()
    await t.set_option(pane, "monitor-activity", "on")
    await t.set_option(pane, "monitor-silence", "1")
    await t.set_option(pane, "monitor-bell", "on")
    for hook_name, kind in [
        ("alert-activity", "activity"),
        ("alert-silence", "silence"),
        ("alert-bell", "bell"),
    ]:
        env = f'TMUXLLM_SOCKET="{socket_path}" '
        cmd = f"run-shell '{env}{trigger} {kind} #{{pane_id}}'"
        await t.set_hook(pane, hook_name, cmd)
```

**Step 4:** Run `pytest -m tmux tests/test_installer.py -v`. Green. Commit.

### Task 4.2 — Unix socket listener

**Files:**
- Create: `src/tmuxllm/sensor.py`
- Create: `tests/test_sensor.py`

**Step 1 — failing test:**

```python
import asyncio
import socket
from pathlib import Path

from tmuxllm.events import Kind
from tmuxllm.sensor import HookListener


async def test_listener_receives_activity(tmp_path):
    sock_path = tmp_path / "agent.sock"
    received: list = []

    listener = HookListener(str(sock_path), on_event=received.append)
    task = asyncio.create_task(listener.run())
    await listener.ready.wait()

    # Simulate a tmux hook firing: write a line.
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(str(sock_path))
    s.sendall(b"activity %0\n")
    s.close()

    await asyncio.sleep(0.05)
    listener.stop()
    await task
    assert len(received) == 1
    kind, pane = received[0]
    assert kind is Kind.ACTIVITY
    assert pane == "%0"
```

**Step 2 — implement** (`src/tmuxllm/sensor.py`):

```python
from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

from .events import Kind

_KIND_MAP = {
    "activity": Kind.ACTIVITY,
    "silence": Kind.SILENCE,
    "bell": Kind.BELL,
}


class HookListener:
    def __init__(self, socket_path: str, on_event: Callable[[tuple[Kind, str]], None]):
        self.socket_path = socket_path
        self._on_event = on_event
        self.ready = asyncio.Event()
        self._server: asyncio.base_events.Server | None = None

    async def run(self) -> None:
        if os.path.exists(self.socket_path):
            os.unlink(self.socket_path)
        os.makedirs(Path(self.socket_path).parent, exist_ok=True)
        self._server = await asyncio.start_unix_server(self._handle, path=self.socket_path)
        os.chmod(self.socket_path, 0o600)
        self.ready.set()
        async with self._server:
            await self._server.serve_forever()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async for line in reader:
                parts = line.decode().strip().split(maxsplit=1)
                if len(parts) != 2:
                    continue
                kind_str, pane = parts
                kind = _KIND_MAP.get(kind_str)
                if kind:
                    self._on_event((kind, pane))
        finally:
            writer.close()

    def stop(self) -> None:
        if self._server:
            self._server.close()
```

**Step 3:** Run, green. Commit.

### Task 4.3 — Polling loop (current_command / tpgid)

**Files:** Extend `src/tmuxllm/sensor.py` and `tests/test_sensor.py`.

**Step 1 — failing test:**

```python
import pytest

pytestmark = pytest.mark.tmux

async def test_poller_detects_cmd_change(tmux_server, pane_id):
    from tmuxllm.sensor import Poller
    from tmuxllm.tmux import TmuxClient
    from tmuxllm.events import Kind

    events: list = []
    t = TmuxClient(socket=tmux_server)
    shell_pid = await t.pane_pid(pane_id)
    poller = Poller(t, pane_id, shell_pid=shell_pid, interval_s=0.05, on_event=events.append)

    task = asyncio.create_task(poller.run())
    # Wait for initial snapshot.
    await asyncio.sleep(0.1)
    # Start a blocking command.
    await t.send_keys(pane_id, "sleep 1")
    await t.send_enter(pane_id)
    await asyncio.sleep(0.3)
    poller.stop()
    await task

    kinds = [ev.kind for ev in events]
    assert Kind.TOOL_STARTED in kinds or Kind.CMD_CHANGE in kinds
```

**Step 2 — implement** (append to `sensor.py`):

```python
import time
from dataclasses import dataclass, field

from .events import Event, Tier
from .tmux import TmuxClient


@dataclass
class _Snapshot:
    cmd: str = ""
    tpgid: int = -1


@dataclass
class Poller:
    tmux: TmuxClient
    pane: str
    shell_pid: int
    interval_s: float = 0.1
    on_event: Callable[[Event], None] = lambda ev: None  # type: ignore[assignment]
    _stop: asyncio.Event = field(default_factory=asyncio.Event)
    _snap: _Snapshot = field(default_factory=_Snapshot)

    async def _read_tpgid(self, tty: str) -> int:
        # ps -o tpgid= -t <tty>
        proc = await asyncio.create_subprocess_exec(
            "ps", "-o", "tpgid=", "-t", tty.removeprefix("/dev/"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        for line in out.decode().splitlines():
            try:
                return int(line.strip())
            except ValueError:
                continue
        return -1

    async def run(self) -> None:
        tty = await self.tmux.pane_tty(self.pane)
        while not self._stop.is_set():
            now = time.time()
            cmd = await self.tmux.current_command(self.pane)
            tpgid = await self._read_tpgid(tty)
            if cmd != self._snap.cmd and self._snap.cmd:
                self.on_event(Event(ts=now, tier=Tier.HIGH, kind=Kind.CMD_CHANGE,
                                    payload={"from": self._snap.cmd, "to": cmd}))
            if tpgid != self._snap.tpgid and self._snap.tpgid != -1:
                kind = Kind.PROMPT_READY if tpgid == self.shell_pid else Kind.TOOL_STARTED
                self.on_event(Event(ts=now, tier=Tier.HIGH, kind=kind,
                                    payload={"tpgid": tpgid}))
            self._snap = _Snapshot(cmd=cmd, tpgid=tpgid)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
```

**Step 3:** Run, green. Commit.

### Task 4.4 — Regex pass (debounced, 10 Hz)

**Files:** Extend `src/tmuxllm/sensor.py` + tests.

**Step 1 — failing test** (unit-level, no tmux needed):

```python
async def test_regex_pass_emits_pattern_match():
    from tmuxllm.sensor import RegexScanner
    from tmuxllm.classifier import DEFAULT_PATTERNS
    from tmuxllm.events import Kind

    events: list = []
    async def fake_capture() -> str:
        return "Please enter sudo Password: "

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=events.append)
    await scanner.scan_once()
    kinds = [e.kind for e in events]
    assert Kind.PATTERN_MATCH in kinds

async def test_regex_pass_debounces():
    from tmuxllm.sensor import RegexScanner
    from tmuxllm.classifier import DEFAULT_PATTERNS

    calls = 0
    async def fake_capture() -> str:
        nonlocal calls
        calls += 1
        return "error: boom"

    scanner = RegexScanner(DEFAULT_PATTERNS, capture=fake_capture, on_event=lambda e: None,
                           min_interval_s=0.1)
    await scanner.scan_once()
    # Second call within window should no-op.
    await scanner.scan_once()
    assert calls == 1
```

**Step 2 — implement** (append):

```python
from typing import Awaitable


@dataclass
class RegexScanner:
    patterns: tuple
    capture: Callable[[], Awaitable[str]]
    on_event: Callable[[Event], None]
    min_interval_s: float = 0.1
    _last_scan_ts: float = 0.0

    async def scan_once(self) -> None:
        now = time.time()
        if now - self._last_scan_ts < self.min_interval_s:
            return
        self._last_scan_ts = now
        text = await self.capture()
        from .classifier import PatternMatcher
        hits = PatternMatcher(self.patterns).scan(text)
        for h in hits:
            self.on_event(Event(
                ts=now, tier=Tier.HIGH, kind=Kind.PATTERN_MATCH,
                payload={"name": h.name, "count": h.count, "sample": h.sample},
            ))
```

**Step 3:** Run, green. Commit.

```
git commit -am "feat(sensor): hook listener, poller, regex scanner"
```

---

## M5 — Event pipeline smoke test

**Goal:** Everything M0–M4 wired up: a single `asyncio.TaskGroup` running HookListener + Poller + RegexScanner feeding an AgentState. No Reasoner yet — just confirm events flow and epoch advances.

### Task 5.1 — `PipelineRunner` integration

**Files:**
- Create: `src/tmuxllm/pipeline.py`
- Create: `tests/test_pipeline.py`

**Step 1 — failing test:**

```python
import asyncio
import pytest
from tmuxllm.tmux import TmuxClient
from tmuxllm.state import AgentState
from tmuxllm.installer import install_pane_hooks
from tmuxllm.pipeline import PipelineRunner

pytestmark = pytest.mark.tmux

async def test_pipeline_observes_real_cmd(tmp_path, tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    sock_path = tmp_path / "agent.sock"
    await install_pane_hooks(t, pane_id, socket_path=str(sock_path))

    state = AgentState()
    runner = PipelineRunner(t, pane_id, state, socket_path=str(sock_path))

    async with asyncio.TaskGroup() as tg:
        task = tg.create_task(runner.run())
        await runner.ready.wait()

        await t.send_keys(pane_id, "echo pipeline")
        await t.send_enter(pane_id)
        await asyncio.sleep(0.8)

        runner.stop()
    # Any events at all?
    assert state.epoch > 0
    kinds = {ev.kind for ev in state.recent_events()}
    assert kinds  # at least one high-tier event landed
```

**Step 2 — implement** (`src/tmuxllm/pipeline.py`):

```python
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .classifier import DEFAULT_PATTERNS, classify_tier
from .events import Event, Kind, Tier
from .sensor import HookListener, Poller, RegexScanner
from .state import AgentState
from .tmux import TmuxClient


@dataclass
class PipelineRunner:
    tmux: TmuxClient
    pane: str
    state: AgentState
    socket_path: str
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    def _ingest_hook(self, msg: tuple[Kind, str]) -> None:
        kind, _pane_id = msg
        payload: dict = {}
        tier = classify_tier(kind, payload)
        self.state.push(Event(ts=time.time(), tier=tier, kind=kind, payload=payload))

    def _ingest_event(self, ev: Event) -> None:
        # Events from poller/scanner already carry correct tier; just push.
        self.state.push(ev)

    async def run(self) -> None:
        shell_pid = await self.tmux.pane_pid(self.pane)
        listener = HookListener(self.socket_path, on_event=self._ingest_hook)
        poller = Poller(self.tmux, self.pane, shell_pid=shell_pid, on_event=self._ingest_event)
        scanner = RegexScanner(
            DEFAULT_PATTERNS,
            capture=lambda: self.tmux.capture_pane(self.pane, scrollback=100),
            on_event=self._ingest_event,
        )

        async def scan_loop():
            while not self._stop.is_set():
                await scanner.scan_once()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=0.1)
                except asyncio.TimeoutError:
                    pass

        async with asyncio.TaskGroup() as tg:
            tg.create_task(listener.run())
            tg.create_task(poller.run())
            tg.create_task(scan_loop())
            self.ready.set()
            await self._stop.wait()
            listener.stop()
            poller.stop()

    def stop(self) -> None:
        self._stop.set()
```

**Step 3:** Run `pytest -m tmux tests/test_pipeline.py -v`. Green. Commit.

```
git commit -am "feat(pipeline): wire Sensor→Classifier→State (no Reasoner yet)"
```

---

## M6 — Compactor

**Goal:** When event log grows past limit, summarise evicted events into `rolling_summary` as bullet lines grouped by `cmd_change` span. Deterministic only; no LLM.

### Task 6.1 — Span grouping + summariser

**Files:**
- Create: `src/tmuxllm/compactor.py`
- Create: `tests/test_compactor.py`

**Step 1 — failing tests:**

```python
from tmuxllm.compactor import compact_spans
from tmuxllm.events import Event, Kind, Tier


def ev(kind: Kind, ts: float, **payload) -> Event:
    return Event(ts=ts, tier=Tier.HIGH, kind=kind, payload=payload)


def test_empty_returns_empty_string():
    assert compact_spans([]) == ""

def test_single_span_summarises():
    evicted = [
        ev(Kind.CMD_CHANGE, 1.0, to="npm"),
        ev(Kind.ACTIVITY, 1.5),
        ev(Kind.PROMPT_READY, 5.0),
    ]
    out = compact_spans(evicted)
    assert "cmd=npm" in out
    assert "events=" in out

def test_multiple_spans_produce_multiple_lines():
    evicted = [
        ev(Kind.CMD_CHANGE, 1.0, to="npm"),
        ev(Kind.PROMPT_READY, 3.0),
        ev(Kind.CMD_CHANGE, 4.0, to="pytest"),
        ev(Kind.PATTERN_MATCH, 4.5, name="error", count=2),
        ev(Kind.PROMPT_READY, 9.0),
    ]
    lines = compact_spans(evicted).splitlines()
    assert len(lines) == 2
    assert "pytest" in lines[1]
    assert "error" in lines[1]
```

**Step 2 — implement:**

```python
from collections import Counter
from .events import Event, Kind


def compact_spans(evicted: list[Event]) -> str:
    if not evicted:
        return ""
    spans: list[list[Event]] = []
    current: list[Event] = []
    for e in evicted:
        if e.kind is Kind.CMD_CHANGE and current:
            spans.append(current)
            current = []
        current.append(e)
    if current:
        spans.append(current)

    lines: list[str] = []
    for span in spans:
        cmd = next((e.payload.get("to") for e in span if e.kind is Kind.CMD_CHANGE), "?")
        start = span[0].ts
        regex_hits = Counter()
        for e in span:
            if e.kind is Kind.PATTERN_MATCH:
                regex_hits[e.payload.get("name", "?")] += e.payload.get("count", 1)
        hits_str = ", ".join(f"{k} x{v}" for k, v in regex_hits.items())
        bits = [f"T-{int(start)}s", f"cmd={cmd}", f"events={len(span)}"]
        if hits_str:
            bits.append(f"regex_hits=[{hits_str}]")
        lines.append(" ".join(bits))
    return "\n".join(lines)
```

**Step 3:** Run, green. Commit.

### Task 6.2 — Background compactor task

**Files:** Extend `compactor.py` + tests.

**Step 1 — failing test:**

```python
import asyncio
from tmuxllm.compactor import BackgroundCompactor
from tmuxllm.state import AgentState
from tmuxllm.events import Event, Kind, Tier


async def test_compactor_summarises_when_log_grows():
    state = AgentState(max_events=5)
    comp = BackgroundCompactor(state, max_age_s=0.05, poll_s=0.02)
    task = asyncio.create_task(comp.run())
    # Stuff log with old events.
    import time
    t0 = time.time() - 10
    for i in range(10):
        state.push(Event(ts=t0 + i * 0.01, tier=Tier.HIGH, kind=Kind.CMD_CHANGE,
                         payload={"to": "x"}))
    await asyncio.sleep(0.15)
    comp.stop()
    await task
    assert "cmd=x" in state.rolling_summary
```

**Step 2 — implement** (append):

```python
import asyncio
import time
from dataclasses import dataclass, field
from .state import AgentState


@dataclass
class BackgroundCompactor:
    state: AgentState
    max_age_s: float = 60.0
    poll_s: float = 1.0
    _stop: asyncio.Event = field(default_factory=asyncio.Event)

    async def run(self) -> None:
        while not self._stop.is_set():
            now = time.time()
            evicted = list(self.state.evict_older_than(self.max_age_s, now))
            if evicted:
                added = compact_spans(evicted)
                if added:
                    sep = "\n" if self.state.rolling_summary else ""
                    self.state.rolling_summary += sep + added
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.poll_s)
            except asyncio.TimeoutError:
                pass

    def stop(self) -> None:
        self._stop.set()
```

**Step 3:** Run, green. Commit.

```
git commit -am "feat(compactor): deterministic span-based summariser + bg task"
```

---

## M7 — Payload builder

**Goal:** Materialise the 3-layer Rich payload described in design §6: system + rolling summary + recent events + current observation (visible pane, scrollback, cursor, dims, process info, last 5 actions).

### Task 7.1 — `build_rich_payload` function

**Files:**
- Create: `src/tmuxllm/payload.py`
- Create: `tests/test_payload.py`

**Step 1 — failing test:**

```python
import pytest
from tmuxllm.payload import build_rich_payload, ActionRecord
from tmuxllm.state import AgentState
from tmuxllm.events import Event, Kind, Tier

pytestmark = pytest.mark.tmux


async def test_payload_structure(tmux_server, pane_id):
    from tmuxllm.tmux import TmuxClient
    t = TmuxClient(socket=tmux_server)

    state = AgentState()
    state.rolling_summary = "T-100s cmd=npm exit=0 events=20"
    state.push(Event(ts=1.0, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "pytest"}))
    action_hist: list[ActionRecord] = []

    payload = await build_rich_payload(
        tmux=t, pane=pane_id, state=state, action_history=action_hist, goal="run tests",
    )
    assert payload["goal"] == "run tests"
    assert payload["rolling_summary"].startswith("T-100s")
    assert len(payload["recent_events"]) == 1
    assert "visible" in payload["current_observation"]
    assert payload["current_observation"]["epoch"] == state.epoch
```

**Step 2 — implement:**

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .state import AgentState
from .tmux import TmuxClient


@dataclass(frozen=True)
class ActionRecord:
    ts: float
    epoch: int
    tool: str
    args: dict[str, Any]


async def build_rich_payload(
    *,
    tmux: TmuxClient,
    pane: str,
    state: AgentState,
    action_history: list[ActionRecord],
    goal: str,
    scrollback_lines: int = 200,
) -> dict[str, Any]:
    visible = await tmux.capture_pane(pane, ansi=True)
    scrollback = await tmux.capture_pane(pane, scrollback=scrollback_lines)
    cmd = await tmux.current_command(pane)

    return {
        "goal": goal,
        "rolling_summary": state.rolling_summary,
        "recent_events": [
            {"ts": e.ts, "tier": e.tier.value, "kind": e.kind.value, "payload": e.payload}
            for e in state.recent_events()
        ],
        "current_observation": {
            "epoch": state.epoch,
            "visible": visible,
            "scrollback": scrollback,
            "current_command": cmd,
        },
        "action_history": [
            {"ts": a.ts, "epoch": a.epoch, "tool": a.tool, "args": a.args}
            for a in action_history[-5:]
        ],
    }
```

**Step 3:** Run, green. Commit.

```
git commit -am "feat(payload): Rich 3-layer observation payload"
```

---

## M8 — Provider profile + LLM wrapper

**Goal:** YAML capability profile loader; LiteLLM wrapper around streaming tool-use calls; a `FakeLLM` test double.

### Task 8.1 — Profile loader

**Files:**
- Create: `src/tmuxllm/providers.py`
- Create: `config/providers/claude-opus.yaml`
- Create: `tests/test_providers.py`

**Step 1 — write profile** (`config/providers/claude-opus.yaml`):

```yaml
model: anthropic/claude-opus-4-6
context_window: 200000
tool_use_native: true
prompt_caching: true
settling_window_ms: 300
layer2_max_events: 64
layer2_max_age_s: 60
snapshot_scrollback_lines: 200
```

**Step 2 — failing test:**

```python
def test_load_claude_opus_profile():
    from tmuxllm.providers import load_profile
    p = load_profile("config/providers/claude-opus.yaml")
    assert p.model.startswith("anthropic/")
    assert p.settling_window_ms == 300
    assert p.snapshot_scrollback_lines == 200
```

**Step 3 — implement:**

```python
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Profile:
    model: str
    context_window: int
    tool_use_native: bool
    prompt_caching: bool
    settling_window_ms: int
    layer2_max_events: int
    layer2_max_age_s: int
    snapshot_scrollback_lines: int
    api_base: str | None = None
    api_key_env: str | None = None


def load_profile(path: str | Path) -> Profile:
    raw = yaml.safe_load(Path(path).read_text())
    return Profile(**raw)
```

**Step 4:** Run, green. Commit.

### Task 8.2 — Tool schema definitions

**Files:**
- Create: `src/tmuxllm/tools.py`
- Create: `tests/test_tools.py`

**Step 1 — failing test:**

```python
def test_tool_schema_shape():
    from tmuxllm.tools import TOOL_SCHEMAS
    names = {t["name"] for t in TOOL_SCHEMAS}
    assert names == {"send_keys", "send_signal", "wait", "observe", "done"}
```

**Step 2 — implement:**

```python
TOOL_SCHEMAS: list[dict] = [
    {
        "name": "send_keys",
        "description": "Type literal characters into the pane (no named keys like Enter). Use a separate send_keys with '\\r' if you need to submit.",
        "input_schema": {
            "type": "object",
            "properties": {"keys": {"type": "string"}},
            "required": ["keys"],
        },
    },
    {
        "name": "send_signal",
        "description": "Send a Unix signal to the foreground process group. SIGINT for Ctrl-C, SIGTERM for soft kill.",
        "input_schema": {
            "type": "object",
            "properties": {"signal": {"type": "string", "enum": ["SIGINT", "SIGTERM", "SIGKILL"]}},
            "required": ["signal"],
        },
    },
    {
        "name": "wait",
        "description": "Pause the reasoner until the next high-tier event.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "observe",
        "description": "No-op. Call when you want to keep watching without acting; reasoner will re-reason on the next event.",
        "input_schema": {
            "type": "object",
            "properties": {"note": {"type": "string"}},
        },
    },
    {
        "name": "done",
        "description": "End the session. Provide a summary and exit status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "exit_status": {"type": "string", "enum": ["success", "failure", "error"]},
            },
            "required": ["summary", "exit_status"],
        },
    },
]
```

**Step 3:** Run, green. Commit.

### Task 8.3 — `LLMClient` with LiteLLM + `FakeLLM` test double

**Files:**
- Create: `src/tmuxllm/llm.py`
- Create: `src/tmuxllm/testing.py` (FakeLLM)
- Create: `tests/test_llm_fake.py`

**Step 1 — failing test:**

```python
import asyncio
from tmuxllm.testing import FakeLLM, FakeToolCall


async def test_fake_llm_yields_tool_call():
    fake = FakeLLM(responses=[FakeToolCall(name="observe", args={"note": "wait"})])
    call = fake.stream(messages=[], tools=[])
    chunks = []
    async for c in call:
        chunks.append(c)
    # Expose final tool call.
    assert fake.last_tool_call.name == "observe"

async def test_fake_llm_cancellation():
    fake = FakeLLM(responses=[FakeToolCall(name="observe", args={})], delay_s=0.5)

    async def consume():
        async for _ in fake.stream(messages=[], tools=[]):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert fake.was_cancelled
```

**Step 2 — implement** (`src/tmuxllm/testing.py`):

```python
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, AsyncIterator


@dataclass
class FakeToolCall:
    name: str
    args: dict[str, Any]


@dataclass
class FakeLLM:
    responses: list[FakeToolCall]
    delay_s: float = 0.0
    last_tool_call: FakeToolCall | None = None
    was_cancelled: bool = False
    _idx: int = 0

    async def stream(self, *, messages, tools) -> AsyncIterator[dict]:
        if self._idx >= len(self.responses):
            raise RuntimeError("FakeLLM exhausted")
        call = self.responses[self._idx]
        self._idx += 1
        try:
            # Simulate streaming preamble.
            yield {"type": "text_delta", "text": "thinking..."}
            if self.delay_s:
                await asyncio.sleep(self.delay_s)
            yield {"type": "tool_use", "name": call.name, "input": call.args}
            self.last_tool_call = call
        except asyncio.CancelledError:
            self.was_cancelled = True
            raise
```

And `src/tmuxllm/llm.py`:

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol

import litellm


class LLMStream(Protocol):
    async def stream(self, *, messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        ...


@dataclass
class LiteLLMClient:
    model: str
    api_base: str | None = None
    api_key: str | None = None

    async def stream(self, *, messages: list[dict], tools: list[dict]) -> AsyncIterator[dict]:
        resp = await litellm.acompletion(
            model=self.model,
            messages=messages,
            tools=[{"type": "function", "function": t} for t in tools],
            stream=True,
            api_base=self.api_base,
            api_key=self.api_key,
        )
        async for chunk in resp:
            yield chunk  # caller normalises
```

**Step 3:** Run `pytest tests/test_llm_fake.py -v`. Green. Commit.

```
git commit -am "feat(llm): LiteLLMClient + FakeLLM test double + tool schemas"
```

---

## M9 — Reasoner (sync, no gates)

**Goal:** On every high-tier event, build payload, call LLM, record resulting tool call. No cancellation, no settling gate, no `observe` handling yet. Proves the payload/LLM loop works end-to-end.

### Task 9.1 — `Reasoner.reason_once`

**Files:**
- Create: `src/tmuxllm/reasoner.py`
- Create: `tests/test_reasoner.py`

**Step 1 — failing test** (pure, uses FakeLLM):

```python
import asyncio
import pytest
from tmuxllm.events import Event, Kind, Tier
from tmuxllm.state import AgentState
from tmuxllm.reasoner import Reasoner
from tmuxllm.testing import FakeLLM, FakeToolCall


class StubPayloadBuilder:
    async def __call__(self, **_) -> dict:
        return {"goal": "x"}


async def test_reasoner_calls_llm_and_records_tool_call():
    llm = FakeLLM(responses=[FakeToolCall(name="send_keys", args={"keys": "ls\r"})])
    state = AgentState()
    r = Reasoner(
        llm=llm, state=state, build_payload=StubPayloadBuilder(), system_prompt="you are",
    )
    decision = await r.reason_once()
    assert decision.tool_call.name == "send_keys"
    assert decision.reasoning_epoch == state.epoch
```

**Step 2 — implement:**

```python
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Protocol

from .state import AgentState
from .testing import FakeToolCall  # shared dataclass for now
from .tools import TOOL_SCHEMAS


class LLMStreamLike(Protocol):
    def stream(self, *, messages: list[dict], tools: list[dict]): ...


@dataclass(frozen=True)
class Decision:
    tool_call: FakeToolCall
    reasoning_epoch: int


@dataclass
class Reasoner:
    llm: LLMStreamLike
    state: AgentState
    build_payload: Callable[..., Awaitable[dict]]
    system_prompt: str

    async def reason_once(self) -> Decision:
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": repr(obs)},
        ]
        tool_call: FakeToolCall | None = None
        async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
            if chunk.get("type") == "tool_use":
                tool_call = FakeToolCall(name=chunk["name"], args=chunk["input"])
        if tool_call is None:
            tool_call = FakeToolCall(name="observe", args={"note": "no tool selected"})
        return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)
```

**Step 3:** Run, green.

**Step 4 — commit:**

```
git commit -am "feat(reasoner): sync single-shot reasoning with FakeLLM"
```

---

## M10 — Gates + cancellation

**Goal:** Full `reason_loop()`: (α) settling gate before starting a call, (γ) `observe` tool → keep watching, HTTP stream cancelled when interrupt flag fires.

### Task 10.1 — Settling gate helper

**Files:**
- Create: `src/tmuxllm/gates.py`
- Create: `tests/test_gates.py`

**Step 1 — failing test:**

```python
import asyncio
from tmuxllm.gates import wait_for_settling


async def test_settling_waits_quiet_period():
    interrupt = asyncio.Event()
    start = asyncio.get_running_loop().time()
    await wait_for_settling(interrupt, window_s=0.1)
    elapsed = asyncio.get_running_loop().time() - start
    assert elapsed >= 0.1

async def test_settling_restarts_on_new_event():
    interrupt = asyncio.Event()

    async def bump():
        await asyncio.sleep(0.05)
        interrupt.set()
        interrupt.clear()

    start = asyncio.get_running_loop().time()
    bump_task = asyncio.create_task(bump())
    await wait_for_settling(interrupt, window_s=0.1)
    await bump_task
    elapsed = asyncio.get_running_loop().time() - start
    # Should have waited at least 0.05 + 0.1.
    assert elapsed >= 0.15
```

**Step 2 — implement:**

```python
import asyncio


async def wait_for_settling(interrupt: asyncio.Event, window_s: float) -> None:
    while True:
        interrupt.clear()
        try:
            await asyncio.wait_for(interrupt.wait(), timeout=window_s)
        except asyncio.TimeoutError:
            return
```

**Step 3:** Run, green. Commit.

### Task 10.2 — `reason_loop` with gates and HTTP-abort cancellation

**Files:** Extend `reasoner.py` and `tests/test_reasoner.py`.

**Step 1 — failing tests:**

```python
async def test_reason_loop_respects_observe_tool_and_continues():
    llm = FakeLLM(responses=[
        FakeToolCall(name="observe", args={}),
        FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"}),
    ])
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decisions: list = []

    r = Reasoner(llm=llm, state=state, build_payload=StubPayloadBuilder(), system_prompt="",
                 settling_window_s=0.01)

    async def trigger_next():
        await asyncio.sleep(0.05)
        state.push(Event(ts=1, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={"to": "x"}))

    async def collect(d):
        decisions.append(d)

    async with asyncio.TaskGroup() as tg:
        tg.create_task(trigger_next())
        tg.create_task(r.reason_loop(on_decision=collect, terminate_on_done=True))

    assert [d.tool_call.name for d in decisions] == ["observe", "done"]


async def test_reason_loop_cancels_in_flight_on_interrupt():
    llm = FakeLLM(
        responses=[FakeToolCall(name="observe", args={}), FakeToolCall(name="done", args={"summary": "", "exit_status": "success"})],
        delay_s=1.0,  # long call
    )
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    r = Reasoner(llm=llm, state=state, build_payload=StubPayloadBuilder(), system_prompt="",
                 settling_window_s=0.01)

    async def interrupt_mid_call():
        await asyncio.sleep(0.2)
        state.push(Event(ts=2, tier=Tier.HIGH, kind=Kind.CMD_CHANGE, payload={}))

    async with asyncio.TaskGroup() as tg:
        tg.create_task(interrupt_mid_call())
        tg.create_task(r.reason_loop(on_decision=lambda d: None, terminate_on_done=True))

    assert llm.was_cancelled  # first call aborted
```

**Step 2 — extend `Reasoner`:**

```python
from .gates import wait_for_settling


@dataclass
class Reasoner:
    llm: LLMStreamLike
    state: AgentState
    build_payload: Callable[..., Awaitable[dict]]
    system_prompt: str
    settling_window_s: float = 0.3

    async def reason_once_cancellable(self) -> Decision | None:
        reasoning_epoch = self.state.epoch
        obs = await self.build_payload()
        messages = [
            {"role": "system", "content": self.system_prompt},
            {"role": "user", "content": repr(obs)},
        ]

        tool_call: FakeToolCall | None = None

        async def consume():
            nonlocal tool_call
            async for chunk in self.llm.stream(messages=messages, tools=TOOL_SCHEMAS):
                if self.state.interrupt.is_set() and self.state.epoch > reasoning_epoch:
                    raise asyncio.CancelledError
                if chunk.get("type") == "tool_use":
                    tool_call = FakeToolCall(name=chunk["name"], args=chunk["input"])

        try:
            await consume()
        except asyncio.CancelledError:
            return None

        if tool_call is None:
            tool_call = FakeToolCall(name="observe", args={})
        return Decision(tool_call=tool_call, reasoning_epoch=reasoning_epoch)

    async def reason_loop(
        self,
        *,
        on_decision: Callable[[Decision], Awaitable[None] | None],
        terminate_on_done: bool = True,
    ) -> None:
        while True:
            await wait_for_settling(self.state.interrupt, self.settling_window_s)
            decision = await self.reason_once_cancellable()
            if decision is None:
                continue
            result = on_decision(decision)
            if hasattr(result, "__await__"):
                await result
            if decision.tool_call.name == "observe":
                continue
            if terminate_on_done and decision.tool_call.name == "done":
                return
```

**Step 3:** Run, green (may need minor tweaks to FakeLLM cancellation propagation).

**Step 4 — commit:**

```
git commit -am "feat(reasoner): reason_loop with (α) settling + (γ) observe + HTTP-abort"
```

---

## M11 — Dispatcher

**Goal:** Verify-then-act against epoch; translate `send_keys` / `send_signal` / `wait` / `done` tool calls into tmux operations.

### Task 11.1 — Dispatcher skeleton + epoch CAS

**Files:**
- Create: `src/tmuxllm/dispatcher.py`
- Create: `tests/test_dispatcher.py`

**Step 1 — failing test** (no tmux yet, use a stub executor):

```python
import pytest
from tmuxllm.dispatcher import Dispatcher, DispatchResult
from tmuxllm.reasoner import Decision
from tmuxllm.testing import FakeToolCall
from tmuxllm.state import AgentState
from tmuxllm.events import Event, Kind, Tier


class StubExec:
    def __init__(self):
        self.calls = []

    async def send_keys(self, keys): self.calls.append(("keys", keys))
    async def send_signal(self, sig): self.calls.append(("sig", sig))


async def test_dispatcher_accepts_when_epoch_fresh():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    decision = Decision(FakeToolCall("send_keys", {"keys": "ls\r"}), reasoning_epoch=state.epoch)
    result = await d.submit(decision)
    assert result is DispatchResult.EXECUTED
    assert stub.calls == [("keys", "ls\r")]

async def test_dispatcher_rejects_stale_epoch():
    state = AgentState()
    state.push(Event(ts=0, tier=Tier.HIGH, kind=Kind.PROMPT_READY, payload={}))
    decision = Decision(FakeToolCall("send_keys", {"keys": "ls\r"}), reasoning_epoch=state.epoch - 1)
    stub = StubExec()
    d = Dispatcher(state=state, executor=stub)

    result = await d.submit(decision)
    assert result is DispatchResult.STALE
    assert stub.calls == []
```

**Step 2 — implement:**

```python
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol

from .reasoner import Decision
from .state import AgentState


class DispatchResult(Enum):
    EXECUTED = "executed"
    STALE = "stale"
    DONE = "done"
    UNKNOWN_TOOL = "unknown_tool"


class PaneExecutor(Protocol):
    async def send_keys(self, keys: str) -> None: ...
    async def send_signal(self, sig: str) -> None: ...


@dataclass
class Dispatcher:
    state: AgentState
    executor: PaneExecutor

    async def submit(self, decision: Decision) -> DispatchResult:
        if self.state.epoch > decision.reasoning_epoch:
            return DispatchResult.STALE
        tc = decision.tool_call
        match tc.name:
            case "send_keys":
                await self.executor.send_keys(tc.args["keys"])
                return DispatchResult.EXECUTED
            case "send_signal":
                await self.executor.send_signal(tc.args["signal"])
                return DispatchResult.EXECUTED
            case "wait" | "observe":
                return DispatchResult.EXECUTED  # no-op
            case "done":
                return DispatchResult.DONE
            case _:
                return DispatchResult.UNKNOWN_TOOL
```

**Step 3:** Run, green. Commit.

### Task 11.2 — Real tmux `PaneExecutor`

**Files:** Extend `dispatcher.py` + `tests/test_dispatcher.py`.

**Step 1 — failing tmux test:**

```python
import asyncio
import pytest
from tmuxllm.dispatcher import TmuxPaneExecutor
from tmuxllm.tmux import TmuxClient

pytestmark = pytest.mark.tmux


async def test_tmux_executor_send_keys(tmux_server, pane_id):
    t = TmuxClient(socket=tmux_server)
    exe = TmuxPaneExecutor(tmux=t, pane=pane_id, shell_pid=await t.pane_pid(pane_id))
    await exe.send_keys("echo dispatched\r")
    await asyncio.sleep(0.3)
    text = await t.capture_pane(pane_id)
    assert "dispatched" in text
```

**Step 2 — implement:**

```python
import signal as _signal
from .tmux import TmuxClient


@dataclass
class TmuxPaneExecutor:
    tmux: TmuxClient
    pane: str
    shell_pid: int

    async def send_keys(self, keys: str) -> None:
        # If the model included a trailing \r, split into literal + Enter.
        if keys.endswith("\r"):
            await self.tmux.send_keys(self.pane, keys[:-1])
            await self.tmux.send_enter(self.pane)
        else:
            await self.tmux.send_keys(self.pane, keys)

    async def send_signal(self, sig: str) -> None:
        tty = await self.tmux.pane_tty(self.pane)
        # Read foreground pgid.
        proc = await asyncio.create_subprocess_exec(
            "ps", "-o", "tpgid=", "-t", tty.removeprefix("/dev/"),
            stdout=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        pgid = int(out.decode().strip().splitlines()[0])
        if pgid == self.shell_pid:
            return  # nothing to signal; shell is idle
        signum = getattr(_signal, sig)
        import os
        os.killpg(pgid, signum)
```

**Step 3:** Run `pytest -m tmux -v`. Green. Commit.

```
git commit -am "feat(dispatcher): verify-then-act + TmuxPaneExecutor"
```

---

## M12 — CLI + E2E smoke tests

**Goal:** `tmuxllm run --goal "..."` wires all the pieces together. Two E2E tests: happy path + injected failure. Gated behind `@pytest.mark.e2e`; skipped unless `ANTHROPIC_API_KEY` is set.

### Task 12.1 — `tmuxllm.cli:main`

**Files:**
- Create: `src/tmuxllm/cli.py`
- Create: `src/tmuxllm/agent.py` (top-level glue)
- Create: `tests/test_cli.py`

**Step 1 — sketch agent glue** (`src/tmuxllm/agent.py`):

```python
from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass

from .compactor import BackgroundCompactor
from .dispatcher import Dispatcher, DispatchResult, TmuxPaneExecutor
from .installer import install_pane_hooks
from .llm import LiteLLMClient
from .payload import ActionRecord, build_rich_payload
from .pipeline import PipelineRunner
from .providers import Profile, load_profile
from .reasoner import Reasoner
from .state import AgentState
from .tmux import TmuxClient


@dataclass
class AgentConfig:
    pane: str
    socket_path: str
    goal: str
    profile_path: str
    system_prompt: str = "You drive a shell via tmux. Observe and act."


async def run_agent(cfg: AgentConfig) -> str:
    profile: Profile = load_profile(cfg.profile_path)
    t = TmuxClient()
    shell_pid = await t.pane_pid(cfg.pane)
    state = AgentState(max_events=profile.layer2_max_events)

    await install_pane_hooks(t, cfg.pane, socket_path=cfg.socket_path)
    pipeline = PipelineRunner(t, cfg.pane, state, socket_path=cfg.socket_path)

    llm = LiteLLMClient(
        model=profile.model,
        api_base=profile.api_base,
        api_key=os.environ.get(profile.api_key_env or "ANTHROPIC_API_KEY"),
    )

    action_history: list[ActionRecord] = []

    async def payload():
        return await build_rich_payload(
            tmux=t, pane=cfg.pane, state=state, action_history=action_history, goal=cfg.goal,
            scrollback_lines=profile.snapshot_scrollback_lines,
        )

    reasoner = Reasoner(
        llm=llm, state=state, build_payload=payload, system_prompt=cfg.system_prompt,
        settling_window_s=profile.settling_window_ms / 1000,
    )
    executor = TmuxPaneExecutor(tmux=t, pane=cfg.pane, shell_pid=shell_pid)
    dispatcher = Dispatcher(state=state, executor=executor)
    compactor = BackgroundCompactor(state=state, max_age_s=profile.layer2_max_age_s)

    result_holder: dict = {"summary": "", "status": "error"}

    async def handle(decision):
        action_history.append(ActionRecord(
            ts=decision.tool_call.args.get("ts", 0.0), epoch=decision.reasoning_epoch,
            tool=decision.tool_call.name, args=decision.tool_call.args,
        ))
        r = await dispatcher.submit(decision)
        if r is DispatchResult.DONE:
            result_holder["summary"] = decision.tool_call.args.get("summary", "")
            result_holder["status"] = decision.tool_call.args.get("exit_status", "error")

    async with asyncio.TaskGroup() as tg:
        tg.create_task(pipeline.run())
        tg.create_task(compactor.run())
        await pipeline.ready.wait()
        await reasoner.reason_loop(on_decision=handle, terminate_on_done=True)
        pipeline.stop()
        compactor.stop()

    return f"{result_holder['status']}: {result_holder['summary']}"
```

**Step 2 — CLI:**

```python
# src/tmuxllm/cli.py
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid

from .agent import AgentConfig, run_agent


def main() -> int:
    p = argparse.ArgumentParser(prog="tmuxllm")
    p.add_argument("--pane", default=os.environ.get("TMUX_PANE"))
    p.add_argument("--goal", required=True)
    p.add_argument("--profile", default="config/providers/claude-opus.yaml")
    args = p.parse_args()
    if not args.pane:
        print("--pane required (or run inside tmux with TMUX_PANE set)", file=sys.stderr)
        return 2
    sock = f"{os.environ['HOME']}/.tmuxllm/{uuid.uuid4().hex[:8]}.sock"
    os.makedirs(os.path.dirname(sock), exist_ok=True)
    result = asyncio.run(run_agent(AgentConfig(
        pane=args.pane, socket_path=sock, goal=args.goal, profile_path=args.profile,
    )))
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

**Step 3 — CLI test:**

```python
# tests/test_cli.py
import subprocess

def test_cli_help_runs():
    r = subprocess.run(["tmuxllm", "--help"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "goal" in r.stdout.lower()
```

**Step 4:** Run, green. Commit.

```
git commit -am "feat(cli+agent): tmuxllm run entrypoint"
```

### Task 12.2 — E2E happy path

**Files:**
- Create: `tests/e2e/__init__.py` (empty)
- Create: `tests/e2e/fixtures/happy_project/package.json`
- Create: `tests/e2e/fixtures/happy_project/index.test.js`
- Create: `tests/e2e/test_npm_happy.py`

**Step 1 — fixtures:**

`happy_project/package.json`:

```json
{
  "name": "happy",
  "version": "0.0.0",
  "scripts": {"test": "node --test"},
  "devDependencies": {}
}
```

`happy_project/index.test.js`:

```js
import { test } from "node:test";
import { strict as assert } from "node:assert";
test("trivial", () => assert.equal(1 + 1, 2));
```

**Step 2 — E2E test** (`tests/e2e/test_npm_happy.py`):

```python
import os
import asyncio
import shutil
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.tmux]


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="no API key")
@pytest.mark.skipif(shutil.which("npm") is None, reason="no npm")
async def test_e2e_npm_happy(tmp_path, tmux_server, pane_id):
    from tmuxllm.agent import AgentConfig, run_agent
    from tmuxllm.tmux import TmuxClient

    # Copy fixture into a tmp workdir.
    src = Path(__file__).parent / "fixtures" / "happy_project"
    dst = tmp_path / "happy"
    shutil.copytree(src, dst)

    t = TmuxClient(socket=tmux_server)
    await t.send_keys(pane_id, f"cd {dst}")
    await t.send_enter(pane_id)
    await asyncio.sleep(0.3)

    # Agent talks to the *real* tmux socket (not the test socket) via TmuxClient().
    # For this test, we override by driving through the test server directly —
    # see `AgentConfig`'s socket_path for the hook bridge.
    sock = tmp_path / "agent.sock"
    cfg = AgentConfig(
        pane=pane_id,
        socket_path=str(sock),
        goal="Install dependencies with `npm install` and run `npm test`. Report success or failure.",
        profile_path="config/providers/claude-opus.yaml",
    )

    # Note: this needs TmuxClient to accept a socket override in run_agent;
    # add that as a follow-up task (12.3) if not yet there.
    result = await asyncio.wait_for(run_agent(cfg), timeout=180)
    assert "success" in result.lower()
```

**Step 3:** Run (requires `ANTHROPIC_API_KEY`): `pytest -m e2e -v`. If pipeline plumbing needs the tmux socket plumbed through `AgentConfig`, create Task 12.3 to thread `socket: str | None` from `AgentConfig` → `TmuxClient`. Fix, rerun, green.

**Step 4 — commit:**

```
git commit -am "test(e2e): npm happy path agent loop"
```

### Task 12.3 — E2E with injected failure

**Files:**
- Create: `tests/e2e/fixtures/broken_project/package.json` (depends on a non-existent package)
- Create: `tests/e2e/test_npm_broken.py`

**Step 1 — fixture:**

```json
{
  "name": "broken",
  "version": "0.0.0",
  "scripts": {"test": "node --test"},
  "dependencies": {"this-package-does-not-exist-x7q": "1.0.0"}
}
```

**Step 2 — test:** mirror `test_e2e_npm_happy` but assert `"failure" in result.lower()`.

**Step 3:** Run, green. Commit.

```
git commit -am "test(e2e): broken project → agent reports failure"
```

---

## Closing tasks

### Task X.1 — README stub

**Files:** Create `README.md`. One paragraph pointing at the design doc and `CLAUDE.md`. Two-line install + run example. Security callout (LLM has shell access; sandbox appropriately).

Commit:

```
git commit -am "docs: README stub"
```

### Task X.2 — Tag `phase-0`

```
git tag -a phase-0 -m "MVP: single-pane Anthropic-only observation loop"
```

---

## Ultra-think notes (read before you start)

1. **Hook script must not be Python.** Python interpreter start is ~50–200ms; tmux hooks can fire at 10+ Hz. The shell script + `socat` keeps each invocation at 2–5ms. If `socat` isn't installed, fall back to `nc -U` — both are POSIX-common.

2. **`pane_current_command` is not an inode-stable signal.** In zsh/fish, the prompt redraw can flip `pane_current_command` briefly during completion. The `tpgid` check is authoritative; treat `CMD_CHANGE` as a hint, `PROMPT_READY` as the contract.

3. **The epoch is the only source of truth for "is this reasoning still valid".** Don't look at timestamps or "is the interrupt flag still set" — it can be set and cleared between checks. `state.epoch > reasoning_epoch` is the one true check.

4. **Tests against a real tmux server are cheap.** ~30ms to start, ~10ms to tear down. The `tmux_server` fixture gives each test total isolation (unique `-L socketname`). Prefer this over mocking `subprocess`.

5. **`FakeLLM.was_cancelled`** is the cleanest way to assert "the HTTP stream got aborted". If you ever wire LiteLLM into cancellation tests, verify the real HTTP connection closes — some LLM clients don't propagate `CancelledError` into connection teardown.

6. **`send_keys` trailing `\r`** is a small but real footgun: `tmux send-keys -l` types a literal `\r` as two characters unless you split into literal-part + named-Enter. The executor in Task 11.2 handles this.

7. **The E2E test is the real correctness check.** Unit green is necessary but insufficient. If E2E fails, don't paper over it — treat it as a real bug and look at the payload/response trace.

8. **No Haiku fallback in Phase 0.** If `rolling_summary` grows, it grows. We'll wire Haiku compaction in Phase 1 where it belongs. Don't let a token-budget concern contaminate the MVP.

9. **Security reminder to the agent operator:** the LLM can run `rm -rf /`. This MVP is for authorised use on isolated VMs / containers. Don't run it on your daily-driver shell without a sandbox.

---

## Done when

- [ ] `pytest` all green (excluding `e2e`).
- [ ] `pytest -m e2e` green with `ANTHROPIC_API_KEY` exported.
- [ ] `tmuxllm run --pane %0 --goal "..."` completes and prints `success: ...` or `failure: ...`.
- [ ] `git tag phase-0` exists.
