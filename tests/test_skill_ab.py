"""Tests for the skill A/B comparison harness."""

from __future__ import annotations

import subprocess
import sys

from tools.skill_ab import (
    AggResult,
    RunResult,
    _aggregate,
    _parse_run,
    _run_with_skill,
)


def test_parse_run_extracts_tokens_from_stderr():
    """tokens: in=N out=N cache_read=N cache_creation=N is parsed."""
    stdout = (
        '{"status": "success", "summary": "ok", "decisions": 5, '
        '"tokens": {"input_tokens": 100, "output_tokens": 20, '
        '"cache_read_tokens": 50, "cache_creation_tokens": 0}}'
    )
    stderr = "some line\ntokens: in=100 out=20 cache_read=50 cache_creation=0\n"
    r = _parse_run("test", stdout, stderr, 1.5)
    assert r.input_tokens == 100
    assert r.output_tokens == 20
    assert r.cache_read_tokens == 50
    assert r.decisions == 5


def test_parse_run_falls_back_to_json_tokens():
    """No stderr token line → use the JSON payload's tokens block."""
    stdout = (
        '{"status": "success", "summary": "ok", "decisions": 3, '
        '"tokens": {"input_tokens": 10, "output_tokens": 2, '
        '"cache_read_tokens": 0, "cache_creation_tokens": 0}}'
    )
    r = _parse_run("test", stdout, "", 0.5)
    assert r.input_tokens == 10
    assert r.output_tokens == 2


def test_parse_run_handles_empty_stdout():
    """Empty stdout must not crash; status defaults to 'error'."""
    r = _parse_run("test", "", "", 0.0)
    assert r.status == "error"
    assert r.summary == "<no payload parsed>"
    assert r.decisions == 0
    assert r.input_tokens == 0


def test_parse_run_handles_non_json_stdout():
    """Non-JSON stdout (e.g. traceback) must not crash; status='error'."""
    r = _parse_run("test", "some traceback\nfailed\n", "", 0.0)
    assert r.status == "error"
    assert r.summary == "<no payload parsed>"


def test_parse_run_finds_json_when_not_last_line():
    """Walk from bottom; pick the first parseable JSON line."""
    stdout = (
        '{"status":"success","summary":"ok","decisions":1,'
        '"tokens":{"input_tokens":1,"output_tokens":1,'
        '"cache_read_tokens":0,"cache_creation_tokens":0}}\n'
        "DeprecationWarning: ...\n"
    )
    r = _parse_run("test", stdout, "", 0.0)
    assert r.status == "success"
    assert r.summary == "ok"
    assert r.decisions == 1


def test_run_with_skill_reads_result_json(tmp_path, monkeypatch):
    """When a skill writes $WS/result.json, the harness reads it instead of stdout."""
    skill_dir = tmp_path / "fake-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: fake-skill\ndescription: t\n---")
    run_sh = skill_dir / "run.sh"
    run_sh.write_text(
        "#!/bin/bash\n"
        'cat > "$WS/result.json" <<EOF\n'
        '{"status":"success","summary":"fake","decisions":7,'
        '"tokens":{"input_tokens":111,"output_tokens":22,'
        '"cache_read_tokens":0,"cache_creation_tokens":0}}\n'
        "EOF\n",
    )
    run_sh.chmod(0o755)
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", str(tmp_path))

    ws = tmp_path / "ws-with"
    ws.mkdir()
    r = _run_with_skill("fake-skill", ws=str(ws))
    assert r.status == "success"
    assert r.summary == "fake"
    assert r.decisions == 7
    assert r.input_tokens == 111
    assert r.output_tokens == 22


def test_run_with_skill_reads_pretty_printed_result_json(tmp_path, monkeypatch):
    """`jq` without -c emits multi-line JSON; the harness must still parse it."""
    skill_dir = tmp_path / "pretty-skill"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: pretty-skill\ndescription: t\n---")
    run_sh = skill_dir / "run.sh"
    run_sh.write_text(
        "#!/bin/bash\n"
        'cat > "$WS/result.json" <<EOF\n'
        "{\n"
        '  "status": "success",\n'
        '  "summary": "multi-line",\n'
        '  "decisions": 13,\n'
        '  "tokens": {\n'
        '    "input_tokens": 500,\n'
        '    "output_tokens": 50,\n'
        '    "cache_read_tokens": 0,\n'
        '    "cache_creation_tokens": 0\n'
        "  }\n"
        "}\n"
        "EOF\n",
    )
    run_sh.chmod(0o755)
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", str(tmp_path))

    ws = tmp_path / "ws-pretty"
    ws.mkdir()
    r = _run_with_skill("pretty-skill", ws=str(ws))
    assert r.status == "success"
    assert r.summary == "multi-line"
    assert r.decisions == 13
    assert r.input_tokens == 500
    assert r.output_tokens == 50


def test_main_pins_ws_for_both_arms(tmp_path, monkeypatch):
    """Both arms must receive a pinned WS env var (no asymmetry).

    Uses a fixture skill (run.sh) and a fake `tmuxllm` shim that each
    record their own $WS into separate files. The harness's main() must
    mint distinct tempdirs and pass them to both arms; we verify both
    files exist and contain different paths.
    """
    # Fixture skill records its WS to wsfile.
    skill_dir = tmp_path / "ws-recorder"
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text("---\nname: ws-recorder\ndescription: t\n---")
    run_sh = skill_dir / "run.sh"
    run_sh.write_text(
        "#!/bin/bash\n"
        'echo "$WS" > "$WS/wsfile"\n'
        'cat > "$WS/result.json" <<EOF\n'
        '{"status":"success","summary":"ok","decisions":0,'
        '"tokens":{"input_tokens":1,"output_tokens":1,'
        '"cache_read_tokens":0,"cache_creation_tokens":0}}\n'
        "EOF\n",
    )
    run_sh.chmod(0o755)

    # Fake `tmuxllm` shim that records its WS and prints valid JSON.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_tmuxllm = bin_dir / "tmuxllm"
    fake_tmuxllm.write_text(
        "#!/bin/bash\n"
        'echo "$WS" > "$WS/wsfile"\n'
        'echo \'{"status":"success","summary":"ok","decisions":0,'
        '"tokens":{"input_tokens":1,"output_tokens":1,'
        '"cache_read_tokens":0,"cache_creation_tokens":0}}\'\n',
    )
    fake_tmuxllm.chmod(0o755)

    # Capture mkdtemp paths so the test can find both WS dirs.
    captured: list[str] = []
    import tempfile as _tf

    real_mkdtemp = _tf.mkdtemp

    def recording_mkdtemp(*a, **kw):
        path = real_mkdtemp(*a, **kw)
        captured.append(path)
        return path

    monkeypatch.setattr(_tf, "mkdtemp", recording_mkdtemp)
    monkeypatch.setenv("TMUXLLM_SKILLS_DIR", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bin_dir}:{__import__('os').environ['PATH']}")

    from tools.skill_ab import main

    rc = main(["--skill", "ws-recorder", "--scratch-goal", "noop"])
    assert rc == 0

    # Two tempdirs were minted; each arm wrote its WS into wsfile there.
    with_dirs = [p for p in captured if "skill-ab-with-" in p]
    without_dirs = [p for p in captured if "skill-ab-without-" in p]
    assert len(with_dirs) == 1
    assert len(without_dirs) == 1
    assert with_dirs[0] != without_dirs[0]
    from pathlib import Path as _Path

    with_wsfile = _Path(with_dirs[0]) / "wsfile"
    without_wsfile = _Path(without_dirs[0]) / "wsfile"
    assert with_wsfile.exists(), "with-skill arm did not see WS"
    assert without_wsfile.exists(), "without-skill arm did not see WS"
    assert with_wsfile.read_text().strip() == with_dirs[0]
    assert without_wsfile.read_text().strip() == without_dirs[0]


def _mk(label: str, in_t: int, out_t: int, wall: float) -> RunResult:
    """Tiny helper to build RunResults for aggregation tests."""
    return RunResult(
        label=label,
        status="success",
        summary="ok",
        decisions=0,
        input_tokens=in_t,
        output_tokens=out_t,
        cache_read_tokens=0,
        cache_creation_tokens=0,
        wall_seconds=wall,
    )


def test_aggregate_computes_mean_and_stddev_for_three_runs():
    """_aggregate over N RunResults returns mean + sample stddev per metric."""
    runs = [
        _mk("with-skill", 100, 10, 1.0),
        _mk("with-skill", 110, 14, 1.5),
        _mk("with-skill", 90, 12, 2.0),
    ]
    agg = _aggregate("with-skill", runs)
    assert isinstance(agg, AggResult)
    assert agg.runs == 3
    assert agg.in_mean == 100.0
    # sample stddev of [100,110,90] = sqrt(200/2) = 10.0
    assert abs(agg.in_sd - 10.0) < 1e-9
    assert agg.out_mean == 12.0
    # sample stddev of [10,14,12] = sqrt(((-2)^2 + 2^2 + 0^2)/2) = sqrt(4) = 2.0
    assert abs(agg.out_sd - 2.0) < 1e-9
    assert agg.wall_mean == 1.5
    assert agg.status == "success"


def test_aggregate_single_run_has_zero_stddev():
    """One run → mean is the single value, stddev is 0."""
    agg = _aggregate("with-skill", [_mk("with-skill", 50, 5, 0.5)])
    assert agg.runs == 1
    assert agg.in_mean == 50.0
    assert agg.in_sd == 0.0
    assert agg.out_sd == 0.0
    assert agg.wall_sd == 0.0


def test_aggregate_propagates_failure_status():
    """If any run failed, aggregated status reports the first non-success."""
    runs = [
        _mk("with-skill", 100, 10, 1.0),
        RunResult(
            label="with-skill",
            status="error",
            summary="boom",
            decisions=0,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            wall_seconds=0.1,
        ),
    ]
    agg = _aggregate("with-skill", runs)
    assert agg.status == "error"


def test_skill_ab_help_runs():
    """Smoke: the harness CLI runs and shows --help. Real A/B is manual."""
    r = subprocess.run(
        [sys.executable, "tools/skill_ab.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0
    assert "--skill" in r.stdout
