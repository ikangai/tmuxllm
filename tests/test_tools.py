from tmuxllm.tools import TOOL_SCHEMAS


def test_tool_schema_shape():
    names = {t["name"] for t in TOOL_SCHEMAS}
    assert names == {"send_keys", "send_signal", "wait", "observe", "done"}


def test_each_tool_has_required_fields():
    for t in TOOL_SCHEMAS:
        assert "name" in t
        assert "description" in t
        assert "input_schema" in t
        assert t["input_schema"]["type"] == "object"


def test_send_keys_requires_keys():
    send_keys = next(t for t in TOOL_SCHEMAS if t["name"] == "send_keys")
    assert send_keys["input_schema"]["required"] == ["keys"]
    assert "keys" in send_keys["input_schema"]["properties"]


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
