TOOL_SCHEMAS: list[dict] = [
    {
        "name": "send_keys",
        "description": (
            "Type literal characters into the pane (no named keys like Enter). "
            "Use a separate send_keys with '\\r' if you need to submit."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"keys": {"type": "string"}},
            "required": ["keys"],
        },
    },
    {
        "name": "send_signal",
        "description": (
            "Send a Unix signal to the foreground process group. "
            "SIGINT for Ctrl-C, SIGTERM for soft kill."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "signal": {
                    "type": "string",
                    "enum": ["SIGINT", "SIGTERM", "SIGKILL"],
                }
            },
            "required": ["signal"],
        },
    },
    {
        "name": "wait",
        "description": "Pause the reasoner until the next high-tier event.",
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "observe",
        "description": (
            "No-op. Call when you want to keep watching without acting; "
            "reasoner will re-reason on the next event."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": [],
        },
    },
    {
        "name": "done",
        "description": "End the session. Provide a summary and exit status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "exit_status": {
                    "type": "string",
                    "enum": ["success", "failure", "error"],
                },
            },
            "required": ["summary", "exit_status"],
        },
    },
]
