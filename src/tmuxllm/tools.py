# Named keys accepted by tmux `send-keys` without the `-l` literal flag.
# Curated for common TUI / shell needs: submission (Enter), cancellation
# (Escape), navigation (arrows, Page/Home/End/Tab), editing (BSpace, IC, DC),
# function keys. Modifier combos (C-x, M-x) are intentionally excluded —
# SIGINT goes through send_signal; other modifier use cases are rare in our
# target workloads and keeping the set tight reduces LLM hallucination.
NAMED_KEYS: tuple[str, ...] = (
    "Enter",
    "Tab",
    "BTab",
    "BSpace",
    "Escape",
    "Space",
    "Up",
    "Down",
    "Left",
    "Right",
    "PageUp",
    "PageDown",
    "Home",
    "End",
    "IC",
    "DC",
    "F1",
    "F2",
    "F3",
    "F4",
    "F5",
    "F6",
    "F7",
    "F8",
    "F9",
    "F10",
    "F11",
    "F12",
)


TOOL_SCHEMAS: list[dict] = [
    {
        "name": "send_text",
        "description": (
            "Type literal characters into the pane. Does NOT submit the line — "
            "follow with send_key(key='Enter') to run a shell command."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "send_key",
        "description": (
            "Press one named key (Enter to submit, Escape to cancel, arrows / "
            "Tab / PageUp / F-keys for TUI navigation)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"key": {"type": "string", "enum": list(NAMED_KEYS)}},
            "required": ["key"],
        },
    },
    {
        "name": "send_line",
        "description": (
            "Type literal characters AND press Enter in one call. "
            "Equivalent to send_text + send_key('Enter'); useful when you "
            "want to execute a shell command in one tool call rather than two."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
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
