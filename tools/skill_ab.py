"""A/B token budget comparison: skill-vs-from-scratch.

Runs the same task two ways and prints a comparison table:

  with-skill:    tmuxllm-skill run <skill-name>
  without-skill: tmuxllm --json "<goal that recreates the skill's work>"

Reads each run's --json output and the stderr token-summary line. The
gate is amortization: with-skill cost should be lower than the from-
scratch bootstrap. See docs/plans/2026-04-26-skills-architecture.md
§"Phase 1 verification gate — result and reframe" for why we no longer
target a fixed multiplier.

Usage:
    python tools/skill_ab.py \\
        --skill codebase-trio \\
        --scratch-goal "Two tmuxllm agents (writer/reviewer) ..."

With repeats for variance-aware measurement:
    python tools/skill_ab.py --skill <name> --scratch-goal "..." --repeats 3
"""

# ruff: noqa: T201
from __future__ import annotations

import argparse
import json
import math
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


@dataclass(frozen=True)
class AggResult:
    """Aggregated stats over N runs of the same arm."""

    label: str
    runs: int
    statuses: list[str]
    summaries: list[str]
    in_mean: float
    in_sd: float
    out_mean: float
    out_sd: float
    bill_mean: float
    bill_sd: float
    wall_mean: float
    wall_sd: float

    @property
    def status(self) -> str:
        """Single status: 'success' if all succeeded, else first non-success."""
        for s in self.statuses:
            if s != "success":
                return s
        return "success"

    @property
    def summary(self) -> str:
        """Most recent run's summary (good enough for the trailing print)."""
        return self.summaries[-1] if self.summaries else ""


_TOKENS_RE = re.compile(
    r"tokens: in=(\d+) out=(\d+) cache_read=(\d+) cache_creation=(\d+)",
)


def _safe_last_json(stdout: str) -> dict:
    """Return a JSON object from `stdout`, or {} if none parseable.

    Tries whole-content parse first (handles pretty-printed result.json
    files), then falls back to walking lines bottom-up (handles tmuxllm
    --json's single-line envelope tail with leading log decorations).
    """
    try:
        obj = json.loads(stdout)
    except json.JSONDecodeError:
        pass
    else:
        if isinstance(obj, dict):
            return obj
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


def _run(
    label: str,
    cmd: list[str],
    env: dict[str, str] | None = None,
) -> RunResult:
    """Time and run one command, return a RunResult."""
    start = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, check=False, env=env)
    elapsed = time.monotonic() - start
    if p.returncode != 0:
        print(
            f"{label}: exit {p.returncode}\nstderr:\n{p.stderr}",
            file=sys.stderr,
        )
    return _parse_run(label, p.stdout, p.stderr, elapsed)


def _run_with_skill(skill_name: str, ws: str) -> RunResult:
    """Run a skill, prefer reading $WS/result.json over stdout.

    `run.sh` skills like codebase-trio don't emit JSON on stdout — they
    print human-readable orchestrator output and write the structured
    envelope to $WS/result.json. The caller pins WS to a temp dir, this
    function runs the skill with that WS, then parses result.json. Falls
    back to stdout if the skill doesn't write a result.json (graceful
    degradation for prompt-only skills).
    """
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


def _mean_sd(xs: list[float]) -> tuple[float, float]:
    """Population-style mean and stddev. Returns (mean, 0.0) for n<2."""
    if not xs:
        return (0.0, 0.0)
    mean = sum(xs) / len(xs)
    if len(xs) < 2:
        return (mean, 0.0)
    var = sum((x - mean) ** 2 for x in xs) / (len(xs) - 1)
    return (mean, math.sqrt(var))


def _aggregate(label: str, results: list[RunResult]) -> AggResult:
    """Collapse N RunResults from one arm into mean ± stddev."""
    in_m, in_s = _mean_sd([r.input_tokens for r in results])
    out_m, out_s = _mean_sd([r.output_tokens for r in results])
    bill_m, bill_s = _mean_sd([r.billable_tokens for r in results])
    wall_m, wall_s = _mean_sd([r.wall_seconds for r in results])
    return AggResult(
        label=label,
        runs=len(results),
        statuses=[r.status for r in results],
        summaries=[r.summary for r in results],
        in_mean=in_m,
        in_sd=in_s,
        out_mean=out_m,
        out_sd=out_s,
        bill_mean=bill_m,
        bill_sd=bill_s,
        wall_mean=wall_m,
        wall_sd=wall_s,
    )


def _print_single_table(rows: list[RunResult]) -> None:
    """Single-run table format (preserved verbatim from prior behavior)."""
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


def _print_repeats_table(rows: list[AggResult]) -> None:
    """Multi-run table with mean ± stddev columns."""
    print(
        f"{'label':<16} {'status':<8} {'in_avg±sd':>14} {'out_avg±sd':>14} "
        f"{'bill_avg±sd':>16} {'wall_avg±sd':>14} {'runs':>5}",
    )
    for r in rows:
        in_col = f"{r.in_mean:.0f}±{r.in_sd:.0f}"
        out_col = f"{r.out_mean:.0f}±{r.out_sd:.0f}"
        bill_col = f"{r.bill_mean:.0f}±{r.bill_sd:.0f}"
        wall_col = f"{r.wall_mean:.1f}±{r.wall_sd:.1f}"
        print(
            f"{r.label:<16} {r.status:<8} {in_col:>14} {out_col:>14} "
            f"{bill_col:>16} {wall_col:>14} {r.runs:>5}",
        )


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
    p.add_argument(
        "--repeats",
        type=int,
        default=1,
        help=("Number of times to run each arm (default 1). When >1, table reports mean ± stddev."),
    )
    args = p.parse_args(argv)

    if args.repeats < 1:
        print("--repeats must be >= 1", file=sys.stderr)
        return 2

    with_runs: list[RunResult] = []
    without_runs: list[RunResult] = []
    for _ in range(args.repeats):
        ws_with = tempfile.mkdtemp(prefix="skill-ab-with-")
        ws_without = tempfile.mkdtemp(prefix="skill-ab-without-")
        with_runs.append(_run_with_skill(args.skill, ws=ws_with))
        without_runs.append(
            _run(
                "without-skill",
                ["tmuxllm", "--json", args.scratch_goal],
                env={**os.environ, "WS": ws_without},
            )
        )

    if args.repeats == 1:
        # Preserve original single-run output for backward compatibility.
        rows = [with_runs[0], without_runs[0]]
        _print_single_table(rows)
        print()
        for r in rows:
            print(f"{r.label}: {r.summary}")
        if without_runs[0].billable_tokens > 0:
            ratio = without_runs[0].billable_tokens / max(with_runs[0].billable_tokens, 1)
            print(f"\nratio (without/with): {ratio:.2f}x")
            if ratio > 1.0:
                print("amortizing (with-skill < bootstrap)")
            else:
                print(
                    "anti-amortizing (with-skill >= bootstrap) — skill costs more than rediscovery"
                )
        return 0

    # repeats > 1: aggregate.
    agg_with = _aggregate("with-skill", with_runs)
    agg_without = _aggregate("without-skill", without_runs)
    _print_repeats_table([agg_with, agg_without])
    print()
    print(f"with-skill: {agg_with.summary}")
    print(f"without-skill: {agg_without.summary}")
    if agg_without.bill_mean > 0:
        ratio = agg_without.bill_mean / max(agg_with.bill_mean, 1)
        # Propagate relative stddevs (ratio variance ≈ sum of squared rel sds).
        with_rel = (agg_with.bill_sd / agg_with.bill_mean) if agg_with.bill_mean else 0
        without_rel = agg_without.bill_sd / agg_without.bill_mean
        ratio_sd = ratio * math.sqrt(with_rel**2 + without_rel**2)
        print(
            f"\nratio (without/with): {ratio:.2f}x ± {ratio_sd:.2f}  (n={args.repeats})",
        )
        if ratio > 1.0:
            print("amortizing (with-skill < bootstrap)")
        else:
            print("anti-amortizing (with-skill >= bootstrap) — skill costs more than rediscovery")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
