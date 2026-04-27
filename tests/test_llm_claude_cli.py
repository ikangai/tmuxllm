"""Unit tests for the ClaudeCLIClient JSON-extraction path.

Subprocess invocation isn't tested here — those are de facto e2e and would
hit the real `claude` binary. The interesting brittle surface is the
post-subprocess parsing of result text, which is fully isolated.
"""

from __future__ import annotations

from tmuxllm.llm_claude_cli import _extract_json_object, _flatten_messages


def test_extract_bare_json():
    text = '{"tool_call": {"name": "send_text", "args": {"text": "ls"}}}'
    obj = _extract_json_object(text)
    assert obj == {"tool_call": {"name": "send_text", "args": {"text": "ls"}}}


def test_extract_fenced_json():
    text = "Here:\n```json\n" + '{"tool_call": {"name": "done", "args": {}}}' + "\n```\nThanks."
    obj = _extract_json_object(text)
    assert obj == {"tool_call": {"name": "done", "args": {}}}


def test_extract_unfenced_with_prose_prefix():
    text = 'I will run: {"tool_call": {"name": "send_key", "args": {"key": "Enter"}}}'
    obj = _extract_json_object(text)
    assert obj == {"tool_call": {"name": "send_key", "args": {"key": "Enter"}}}


def test_extract_returns_none_when_no_object():
    assert _extract_json_object("just prose, no object") is None
    assert _extract_json_object("") is None


def test_extract_returns_none_on_unparseable_object():
    # Looks like a JSON object but is malformed — must not raise.
    assert _extract_json_object("{tool_call: bad}") is None


def test_flatten_messages_string_user_content():
    msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hello"},
    ]
    sys_text, user_text = _flatten_messages(msgs)
    assert sys_text == "sys"
    assert user_text == "hello"


def test_flatten_messages_block_user_content():
    """`prompt_caching=True` produces user content as a list of text blocks;
    we concatenate them into one prompt for claude -p."""
    msgs = [
        {"role": "system", "content": "sys"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "stable", "cache_control": {"type": "ephemeral"}},
                {"type": "text", "text": "churning"},
            ],
        },
    ]
    sys_text, user_text = _flatten_messages(msgs)
    assert sys_text == "sys"
    assert "stable" in user_text and "churning" in user_text
