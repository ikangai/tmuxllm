"""Tests for the skill A/B comparison harness."""

from __future__ import annotations

import subprocess
import sys

import pytest

from tools.skill_ab import _parse_run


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


@pytest.mark.e2e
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
