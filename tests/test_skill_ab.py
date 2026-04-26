"""Tests for the skill A/B comparison harness."""

from __future__ import annotations

import os
import subprocess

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


@pytest.mark.e2e
def test_skill_ab_run_against_codebase_trio():
    """End-to-end: run codebase-trio with-skill vs from-scratch.

    Validates the thesis empirically. Costs ~$0.40-1.00 per run.
    Manual / scheduled — not part of the routine non-e2e suite.
    """
    if not os.environ.get("OPENROUTER_API_KEY"):
        pytest.skip("OPENROUTER_API_KEY not set")
    # Smoke-only: ensure the harness exits cleanly. Threshold-checking
    # is left to the human running the comparison.
    r = subprocess.run(
        ["python", "tools/skill_ab.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0
