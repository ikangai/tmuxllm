"""Agent-level concerns that don't fit neatly into a lower-layer module test."""
from __future__ import annotations

from tmuxllm.agent import _DEFAULT_SYSTEM_PROMPT


def test_default_system_prompt_warns_about_prompt_injection():
    """Pane output is under the pane's control — any program the LLM runs
    can emit text crafted to look like instructions. The default prompt
    must tell the model to treat pane content as data, not commands,
    otherwise the README §Security "enforcement list" is misleading.
    """
    prompt = _DEFAULT_SYSTEM_PROMPT.lower()
    # The exact wording can drift; guard the concept by looking for signal
    # words that together prove injection defence is present.
    assert "untrusted" in prompt
    assert "instruction" in prompt
    assert "pane output" in prompt or "pane_log" in prompt or "pane content" in prompt


def test_default_system_prompt_describes_tool_usage():
    """Sanity: the anti-injection addition must not have clobbered the
    functional tool instructions."""
    for tool in ("send_text", "send_key", "send_signal", "wait", "observe", "done"):
        assert tool in _DEFAULT_SYSTEM_PROMPT, f"system prompt missing {tool}"


def test_default_system_prompt_explains_compressed_scrollback_marker():
    """Diff-compression replaces `scrollback` with a `<COMPRESSED: ...>`
    string when its bytes duplicate the pane_log tail. The LLM must be
    told that convention explicitly — otherwise a marker sighting looks
    like an error or adversarial injection."""
    assert "<COMPRESSED:" in _DEFAULT_SYSTEM_PROMPT
    assert "pane_log" in _DEFAULT_SYSTEM_PROMPT
