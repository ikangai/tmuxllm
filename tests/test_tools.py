from tmuxllm.tools import NAMED_KEYS, TOOL_SCHEMAS


def test_tool_schema_shape():
    names = {t["name"] for t in TOOL_SCHEMAS}
    assert names == {
        "send_text",
        "send_key",
        "send_line",
        "send_signal",
        "wait",
        "observe",
        "done",
    }


def test_send_line_requires_text():
    """send_line is type+Enter atomic; takes the same `text` arg as send_text.

    Exists for smaller models that consistently forget to follow send_text
    with send_key('Enter'); see plan doc §"Run 4 / minimax-m2.7" finding
    on the explicit-Enter dialect being a model-quality discriminator.
    """
    send_line = next(t for t in TOOL_SCHEMAS if t["name"] == "send_line")
    assert send_line["input_schema"]["required"] == ["text"]
    assert "text" in send_line["input_schema"]["properties"]
    assert send_line["input_schema"]["properties"]["text"]["type"] == "string"


def test_each_tool_has_required_fields():
    for t in TOOL_SCHEMAS:
        assert "name" in t
        assert "description" in t
        assert "input_schema" in t
        assert t["input_schema"]["type"] == "object"


def test_send_text_requires_text():
    send_text = next(t for t in TOOL_SCHEMAS if t["name"] == "send_text")
    assert send_text["input_schema"]["required"] == ["text"]
    assert "text" in send_text["input_schema"]["properties"]


def test_send_key_requires_key_with_enum():
    send_key = next(t for t in TOOL_SCHEMAS if t["name"] == "send_key")
    assert send_key["input_schema"]["required"] == ["key"]
    prop = send_key["input_schema"]["properties"]["key"]
    assert prop["type"] == "string"
    # Enum must include the common TUI navigation keys the design doc calls out,
    # plus Enter (submit) and Escape (cancel). Providers that honour JSON Schema
    # enum validation will reject typos at the tool-use site.
    enum = set(prop["enum"])
    for required in ("Enter", "Escape", "Tab", "BSpace", "Up", "Down", "F3"):
        assert required in enum, f"{required!r} missing from send_key enum"


def test_send_key_enum_matches_named_keys_constant():
    """The dispatcher validates against NAMED_KEYS; schema and dispatcher must agree."""
    send_key = next(t for t in TOOL_SCHEMAS if t["name"] == "send_key")
    assert set(send_key["input_schema"]["properties"]["key"]["enum"]) == set(NAMED_KEYS)


def test_dispatcher_allowed_keys_matches_tool_schema():
    """Belt-and-braces: the schema enum and the dispatcher's _ALLOWED_KEYS set
    must derive from the same source. A future refactor that hardcodes either
    side must trip this test rather than silently drift."""
    from tmuxllm.dispatcher import _ALLOWED_KEYS

    send_key = next(t for t in TOOL_SCHEMAS if t["name"] == "send_key")
    schema_enum = frozenset(send_key["input_schema"]["properties"]["key"]["enum"])
    assert schema_enum == _ALLOWED_KEYS


def test_send_signal_has_enum():
    send_signal = next(t for t in TOOL_SCHEMAS if t["name"] == "send_signal")
    sig_prop = send_signal["input_schema"]["properties"]["signal"]
    assert sig_prop["type"] == "string"
    assert set(sig_prop["enum"]) == {"SIGINT", "SIGTERM", "SIGKILL"}


def test_done_has_exit_status_enum():
    done = next(t for t in TOOL_SCHEMAS if t["name"] == "done")
    status = done["input_schema"]["properties"]["exit_status"]
    assert set(status["enum"]) == {"success", "failure", "error"}
    assert set(done["input_schema"]["required"]) == {"summary", "exit_status"}


def test_wait_and_observe_have_no_required_fields():
    for name in ("wait", "observe"):
        t = next(x for x in TOOL_SCHEMAS if x["name"] == name)
        assert t["input_schema"].get("required", []) == []


def test_schemas_are_json_safe():
    import json

    # The whole list must serialise — LiteLLM will send it over HTTP.
    json.dumps(TOOL_SCHEMAS)
