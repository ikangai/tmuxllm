"""A/B token budget comparison: skill-vs-from-scratch.

Runs the same task two ways and prints a comparison table:

  with-skill:    tmuxllm-skill run <skill-name>
  without-skill: tmuxllm --json "<goal that recreates the skill's work>"

Reads each run's --json output and the stderr token-summary line.

Usage:
    python tools/skill_ab.py \\
        --skill codebase-trio \\
        --scratch-goal "Three tmuxllm agents (writer/critic/editor) ..."
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class RunResult:
    label: str
    status: str
    summary: str
    decisions: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    wall_seconds: float

    @property
    def billable_tokens(self) -> int:
        # Cache reads bill at ~10% on Anthropic; this is an order-of-magnitude
        # heuristic, not a real cost calc. Use it for relative comparison only.
        return (
            self.input_tokens
            + self.output_tokens
            + self.cache_read_tokens // 10
            + self.cache_creation_tokens
        )


_TOKENS_RE = re.compile(
    r"tokens: in=(\d+) out=(\d+) cache_read=(\d+) cache_creation=(\d+)",
)


def _safe_last_json(stdout: str) -> dict:
    """Walk lines from the bottom; return the first parseable JSON object.

    Returns {} on no match. Tolerates empty stdout, non-JSON noise, and
    trailing decorations after the JSON line.
    """
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    return {}


def _parse_run(label: str, stdout: str, stderr: str, wall_s: float) -> RunResult:
    """Extract status/summary/decisions/tokens from a tmuxllm --json run."""
    payload = _safe_last_json(stdout)
    m = _TOKENS_RE.search(stderr)
    if m:
        in_t, out_t, cr_t, cc_t = (int(g) for g in m.groups())
    else:
        # Fall back to JSON tokens block (some profiles emit no stderr line).
        tok = payload.get("tokens") or {}
        in_t = tok.get("input_tokens", 0)
        out_t = tok.get("output_tokens", 0)
        cr_t = tok.get("cache_read_tokens", 0)
        cc_t = tok.get("cache_creation_tokens", 0)
    return RunResult(
        label=label,
        status=payload.get("status", "error"),
        summary=payload.get("summary", "<no payload parsed>"),
        decisions=payload.get("decisions", 0),
        input_tokens=in_t,
        output_tokens=out_t,
        cache_read_tokens=cr_t,
        cache_creation_tokens=cc_t,
        wall_seconds=wall_s,
    )


def _run(label: str, cmd: list[str]) -> RunResult:
    """Time and run one command, return a RunResult."""
    start = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, check=False)
    elapsed = time.monotonic() - start
    if p.returncode != 0:
        print(
            f"{label}: exit {p.returncode}\nstderr:\n{p.stderr}",
            file=sys.stderr,
        )
    return _parse_run(label, p.stdout, p.stderr, elapsed)


def _run_with_skill(skill_name: str) -> RunResult:
    """Run a skill, prefer reading $WS/result.json over stdout.

    `run.sh` skills like codebase-trio don't emit JSON on stdout — they
    print human-readable orchestrator output and write the structured
    envelope to $WS/result.json. We pin WS to a temp dir, run the skill,
    then parse result.json. Falls back to stdout if the skill doesn't
    write a result.json (graceful degradation for prompt-only skills).
    """
    ws = tempfile.mkdtemp(prefix="skill-ab-with-")
    env = {**os.environ, "WS": ws}
    start = time.monotonic()
    p = subprocess.run(
        [sys.executable, "-m", "tmuxllm.skill_cli", "run", skill_name],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    elapsed = time.monotonic() - start
    if p.returncode != 0:
        print(
            f"with-skill: exit {p.returncode}\nstderr:\n{p.stderr}",
            file=sys.stderr,
        )
    result_json = Path(ws) / "result.json"
    if result_json.exists():
        return _parse_run("with-skill", result_json.read_text(), p.stderr, elapsed)
    print(
        f"warning: {skill_name} did not write {result_json}; falling back to stdout parse",
        file=sys.stderr,
    )
    return _parse_run("with-skill", p.stdout, p.stderr, elapsed)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="skill-ab",
        description="Compare a skill invocation vs from-scratch tmuxllm run.",
    )
    p.add_argument("--skill", required=True)
    p.add_argument(
        "--scratch-goal",
        required=True,
        help="The goal string for the from-scratch tmuxllm invocation.",
    )
    args = p.parse_args(argv)

    with_skill = _run_with_skill(args.skill)
    without = _run("without-skill", ["tmuxllm", "--json", args.scratch_goal])

    rows = [with_skill, without]
    print(
        f"{'label':<16} {'status':<8} {'in':>7} {'out':>6} "
        f"{'cache_r':>8} {'bill':>9} {'decisions':>10} {'wall_s':>8}",
    )
    for r in rows:
        print(
            f"{r.label:<16} {r.status:<8} {r.input_tokens:>7} "
            f"{r.output_tokens:>6} {r.cache_read_tokens:>8} "
            f"{r.billable_tokens:>9} {r.decisions:>10} {r.wall_seconds:>8.1f}",
        )

    if without.billable_tokens > 0:
        ratio = without.billable_tokens / max(with_skill.billable_tokens, 1)
        print(f"\nratio (without/with): {ratio:.2f}x")
        if ratio >= 5:
            print("thesis validated (>=5x savings on this task)")
        else:
            print("thesis NOT validated (<5x savings)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
