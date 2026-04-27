"""LLMStream adapter that drives `claude -p` (Claude Code CLI) instead of LiteLLM.

Targets users on a Claude Pro/Max subscription who want to spend OAuth-flat
quota instead of API credit. Each tmuxllm "decision" becomes one
`claude -p --output-format json --json-schema ...` subprocess call.

Cost note: `claude -p` injects ~18K cache_creation tokens per call (its own
tool/env scaffold), even with `--system-prompt` overriding the default and
`--disallowedTools '*'` disabling tools. That overhead is structural —
unavoidable without `--bare`, which requires `ANTHROPIC_API_KEY` and
disables OAuth. On API pricing this is ~$0.07/call; on a Pro subscription
it counts against the OAuth quota cap.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from .llm import UsageStats


def _render_tools_for_system_prompt(tools: list[dict]) -> str:
    """Translate Anthropic-shaped tools into a textual section for `--system-prompt`.

    `claude -p` doesn't expose Anthropic-native tool-use the way LiteLLM
    does for our other providers; we describe tools in prose and parse the
    LLM's reply on this side. We *intentionally* do NOT pass `--json-schema`
    upstream: claude -p enforces schemas by internal retry, paying ~18K
    cache_creation tokens per re-roll. The reasoner already has a
    parser-retry path (`max_parser_retries`) that handles malformed output
    at one tier higher and ~zero overhead.

    Anti-hallucination is load-bearing here. Unlike native tool-use (where
    the harness executes the call and the model sees the result on the
    next turn), prompt-emitted "tool calls" via claude -p are just text.
    Sonnet 4.6 will confidently fabricate outcomes ("ran X, output was Y")
    if the system prompt doesn't pin pane_log/visible as the only ground
    truth. We say so explicitly.
    """
    lines = [
        "You drive a tmux pane via tool calls executed by an external",
        "harness. Your output is parsed as JSON. Respond with EXACTLY one",
        "JSON object — no prose, no code fences, no leading/trailing text:",
        '  {"tool_call": {"name": "<tool>", "args": {<args>}}}',
        "",
        "GROUND TRUTH RULES — read carefully:",
        "1. Pane state is shown ONLY in current_observation.visible /",
        "   .scrollback / .pane_log. Anything not visible there did NOT",
        "   happen.",
        "2. Your tool_call will be EXECUTED by the harness. You will see",
        "   the effect in the next turn's current_observation. Do NOT",
        "   describe outcomes that are not yet observable.",
        "3. NEVER call `done` until you have OBSERVED the goal state in",
        "   pane output. Calling done prematurely with a fabricated summary",
        "   is a critical failure.",
        "4. action_history shows past tool_calls. If you see a send_text",
        "   you emitted earlier, its effect should now be visible. If it",
        "   is not, your previous call may have failed — try again or",
        "   observe more.",
        "",
        "Available tools:",
    ]
    for t in tools:
        lines.append(f"- {t['name']}: {t.get('description', '').strip()}")
        lines.append(f"  args: {json.dumps(t['input_schema'])}")
    return "\n".join(lines)


def _flatten_messages(messages: list[dict]) -> tuple[str, str]:
    """Return (system_prompt, user_prompt) from the reasoner's messages list.

    The reasoner emits at most one system message and one user message;
    user content may be a string or a list of cache_control-flagged blocks
    (when prompt_caching=True). We concatenate user blocks into one text
    payload — claude -p has its own caching layer, ours doesn't apply here.
    """
    system_text = ""
    user_parts: list[str] = []
    for m in messages:
        role = m.get("role")
        content = m.get("content")
        if role == "system":
            if isinstance(content, str):
                system_text = content
            continue
        if role == "user":
            if isinstance(content, str):
                user_parts.append(content)
            elif isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and "text" in block:
                        user_parts.append(block["text"])
    return system_text, "\n\n".join(user_parts)


_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_BARE_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)


def _extract_json_object(text: str) -> dict | None:
    """Pull a JSON object out of `text` even when wrapped in fences or prose.

    Tries: (1) whole-string parse, (2) ```json ... ``` fenced block,
    (3) first {...} balanced-looking blob. Returns None if none parse.
    """
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        pass
    else:
        return obj if isinstance(obj, dict) else None
    fenced = _FENCED_JSON_RE.search(text)
    if fenced:
        try:
            obj = json.loads(fenced.group(1))
        except json.JSONDecodeError:
            pass
        else:
            return obj if isinstance(obj, dict) else None
    bare = _BARE_OBJECT_RE.search(text)
    if bare:
        try:
            obj = json.loads(bare.group(0))
        except json.JSONDecodeError:
            return None
        return obj if isinstance(obj, dict) else None
    return None


@dataclass
class ClaudeCLIClient:
    """Subprocess-driven LLMStream that talks to `claude -p`.

    `model` is the alias passed to `claude --model` (e.g. "sonnet", "opus",
    "haiku", or a pinned name like "claude-sonnet-4-5").
    """

    model: str = "sonnet"
    timeout_s: float = 300.0
    extra_args: list[str] = field(default_factory=list)

    async def stream(
        self,
        *,
        messages: list[dict],
        tools: list[dict],
    ) -> AsyncIterator[dict[str, Any]]:
        system_text, user_text = _flatten_messages(messages)
        tool_section = _render_tools_for_system_prompt(tools)
        full_system = f"{system_text}\n\n{tool_section}" if system_text else tool_section

        # No --json-schema: see _render_tools_for_system_prompt. The reasoner's
        # max_parser_retries path catches malformed JSON at our tier without
        # paying claude -p's per-retry cache tax.
        cmd = [
            "claude",
            "-p",
            "--model",
            self.model,
            "--output-format",
            "json",
            "--disallowedTools",
            "*",
            "--no-session-persistence",
            "--system-prompt",
            full_system,
            *self.extra_args,
            user_text,
        ]

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=os.environ.copy(),
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=self.timeout_s,
            )
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise RuntimeError(f"claude -p timed out after {self.timeout_s}s") from exc

        if proc.returncode != 0:
            raise RuntimeError(
                f"claude -p exited {proc.returncode}: {stderr_b.decode(errors='replace')}",
            )

        try:
            envelope = json.loads(stdout_b.decode())
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"claude -p returned non-JSON envelope: {stdout_b[:500]!r}",
            ) from exc

        if envelope.get("is_error"):
            raise RuntimeError(
                f"claude -p reported error: {envelope.get('result', '<no message>')}",
            )

        # No --json-schema, so envelope.structured_output is absent. Parse
        # the result text robustly — Sonnet sometimes prepends prose or
        # wraps in code fences despite the system prompt.
        result_text = envelope.get("result") or ""
        structured = _extract_json_object(result_text) or {}

        tc = structured.get("tool_call") or {}
        name = tc.get("name")
        args = tc.get("args") or {}
        if name:
            yield {"type": "tool_use", "name": name, "input": args}
        else:
            # Surface unparseable output to the reasoner's retry path. The
            # reasoner's _is_malformed check (`"_raw" in tc.args`) triggers
            # max_parser_retries with a corrective re-prompt.
            yield {
                "type": "tool_use",
                "name": "observe",
                "input": {"_raw": result_text[:500]},
            }

        usage = envelope.get("usage") or {}
        yield {
            "type": "usage",
            "usage": UsageStats(
                input_tokens=int(usage.get("input_tokens", 0) or 0),
                output_tokens=int(usage.get("output_tokens", 0) or 0),
                cache_read_tokens=int(usage.get("cache_read_input_tokens", 0) or 0),
                cache_creation_tokens=int(usage.get("cache_creation_input_tokens", 0) or 0),
            ),
        }
