import asyncio

from tmuxllm.testing import FakeLLM, FakeToolCall


async def test_fake_llm_yields_tool_call():
    fake = FakeLLM(responses=[FakeToolCall(name="observe", args={"note": "wait"})])
    chunks = []
    async for c in fake.stream(messages=[], tools=[]):
        chunks.append(c)
    assert fake.last_tool_call is not None
    assert fake.last_tool_call.name == "observe"
    assert fake.last_tool_call.args == {"note": "wait"}
    # The stream should contain a tool_use chunk.
    assert any(c.get("type") == "tool_use" for c in chunks)


async def test_fake_llm_cancellation():
    fake = FakeLLM(
        responses=[FakeToolCall(name="observe", args={})],
        delay_s=0.5,
    )

    async def consume():
        async for _ in fake.stream(messages=[], tools=[]):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert fake.was_cancelled


async def test_fake_llm_multiple_calls_drain_responses():
    fake = FakeLLM(
        responses=[
            FakeToolCall(name="send_text", args={"text": "ls"}),
            FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"}),
        ]
    )
    # First call
    async for _ in fake.stream(messages=[], tools=[]):
        pass
    assert fake.last_tool_call.name == "send_text"
    # Second call
    async for _ in fake.stream(messages=[], tools=[]):
        pass
    assert fake.last_tool_call.name == "done"


async def test_fake_llm_exhausted_raises():
    import pytest

    fake = FakeLLM(responses=[FakeToolCall(name="observe", args={})])
    async for _ in fake.stream(messages=[], tools=[]):
        pass
    # Second call — no more responses.
    with pytest.raises(RuntimeError, match="exhausted"):
        async for _ in fake.stream(messages=[], tools=[]):
            pass


def test_litellm_client_exists_with_stream_method():
    """Minimal smoke: LiteLLMClient can be instantiated and exposes .stream."""
    from tmuxllm.llm import LiteLLMClient

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    assert hasattr(client, "stream")
    assert callable(client.stream)


async def test_litellm_passes_raw_anthropic_tools(monkeypatch):
    """Tools must be forwarded in native Anthropic format (with input_schema),
    NOT wrapped in OpenAI `{"type":"function","function":...}` shape.
    LiteLLM's Anthropic handler silently drops schemas if wrapped with the
    wrong key (expects `parameters`, we use `input_schema`)."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        async def empty_gen():
            if False:
                yield None

        return empty_gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    my_tools = [{"name": "send_keys", "description": "x", "input_schema": {"type": "object"}}]
    async for _ in client.stream(messages=[{"role": "user", "content": "hi"}], tools=my_tools):
        pass

    # No OpenAI-style wrapping: litellm must see the raw Anthropic schema.
    assert captured["tools"] == my_tools


async def test_litellm_timeout_propagated(monkeypatch):
    """timeout_s must be forwarded to litellm.acompletion as `timeout`."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        async def empty_gen():
            if False:
                yield None

        return empty_gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7", timeout_s=30.0)
    async for _ in client.stream(messages=[], tools=[]):
        pass

    assert captured.get("timeout") == 30.0


def test_llm_stream_protocol_is_runtime_checkable():
    """LLMStream must be runtime_checkable so consumers can validate duck-types."""
    from tmuxllm.llm import LLMStream
    from tmuxllm.testing import FakeLLM

    assert isinstance(FakeLLM(responses=[]), LLMStream)

    from tmuxllm.llm import LiteLLMClient

    assert isinstance(LiteLLMClient(model="x"), LLMStream)


def test_fake_tool_call_args_is_defensive_copy():
    """Mutating the source dict after construction must not affect the stored args."""
    src = {"keys": "ls\r"}
    call = FakeToolCall(name="send_keys", args=src)
    src["keys"] = "mutated"
    assert call.args == {"keys": "ls\r"}


def test_tool_call_args_are_read_only():
    """External mutation of the returned args view must fail (immutable)."""
    import pytest

    from tmuxllm.llm import ToolCall

    call = ToolCall(name="send_keys", args={"keys": "ls\r"})
    with pytest.raises(TypeError):
        call.args["keys"] = "mutated"  # type: ignore[index]
    assert call.args["keys"] == "ls\r"


def test_fake_tool_call_is_alias_of_tool_call():
    """FakeToolCall is kept as a backward-compatible alias of ToolCall."""
    from tmuxllm.llm import ToolCall

    assert FakeToolCall is ToolCall


async def test_litellm_normalizes_openai_style_tool_deltas(monkeypatch):
    """LiteLLM emits OpenAI-style streaming deltas; LiteLLMClient must accumulate
    them and yield Anthropic-style {type:tool_use, name, input} chunks that the
    Reasoner expects."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    # Simulate litellm's streaming output: name comes in one delta,
    # arguments stream in chunks, then a stop event with finish_reason="tool_calls".
    class Func:
        def __init__(self, name=None, arguments=None):
            self.name = name
            self.arguments = arguments

    class ToolDelta:
        def __init__(self, index=0, id=None, name=None, arguments=None):
            self.index = index
            self.id = id
            self.function = Func(name, arguments)

    class Delta:
        def __init__(self, tool_calls=None):
            self.tool_calls = tool_calls

    class Choice:
        def __init__(self, delta, finish_reason=None):
            self.delta = delta
            self.finish_reason = finish_reason

    class Chunk:
        def __init__(self, choices):
            self.choices = choices

    async def fake_acompletion(**kwargs):
        async def gen():
            # First chunk: tool call starts, name provided.
            yield Chunk([Choice(Delta(tool_calls=[ToolDelta(id="t1", name="send_keys")]))])
            # Second chunk: partial arguments JSON.
            yield Chunk([Choice(Delta(tool_calls=[ToolDelta(arguments='{"keys":')]))])
            # Third chunk: remaining arguments.
            yield Chunk([Choice(Delta(tool_calls=[ToolDelta(arguments=' "ls\\r"}')]))])
            # Final chunk: finish.
            yield Chunk([Choice(Delta(tool_calls=None), finish_reason="tool_calls")])

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    chunks = []
    async for c in client.stream(messages=[], tools=[]):
        chunks.append(c)

    tool_uses = [c for c in chunks if c.get("type") == "tool_use"]
    assert len(tool_uses) == 1
    assert tool_uses[0]["name"] == "send_keys"
    assert tool_uses[0]["input"] == {"keys": "ls\r"}


async def test_litellm_emits_tool_use_when_finish_reason_is_stop(monkeypatch):
    """OpenRouter forwarding Gemini sends finish_reason='stop' for tool
    calls (Gemini's native finish reason is STOP). Our consumer must
    still emit tool_use — the accumulated tool_name is the
    authoritative signal that a tool call landed, not the finish_reason
    string. Real-use bug: the agent hung indefinitely on a 662 ms
    Gemini response because the stream never produced a 'tool_calls'
    finish_reason that matched our exact-match condition."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    class Func:
        def __init__(self, name=None, arguments=None):
            self.name = name
            self.arguments = arguments

    class ToolDelta:
        def __init__(self, index=0, id=None, name=None, arguments=None):
            self.index = index
            self.id = id
            self.function = Func(name, arguments)

    class Delta:
        def __init__(self, tool_calls=None):
            self.tool_calls = tool_calls

    class Choice:
        def __init__(self, delta, finish_reason=None):
            self.delta = delta
            self.finish_reason = finish_reason

    class Chunk:
        def __init__(self, choices):
            self.choices = choices

    async def fake_acompletion(**kwargs):
        async def gen():
            yield Chunk(
                [Choice(Delta(tool_calls=[ToolDelta(id="t1", name="send_line")]))],
            )
            yield Chunk(
                [
                    Choice(
                        Delta(tool_calls=[ToolDelta(arguments='{"text":"echo hi"}')]),
                    ),
                ],
            )
            # Finish with "stop" — what Gemini emits even when tool calls were produced.
            yield Chunk([Choice(Delta(tool_calls=None), finish_reason="stop")])

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="openrouter/google/gemini-3.1-flash-lite-preview")
    chunks = []
    async for c in client.stream(messages=[], tools=[]):
        chunks.append(c)

    tool_uses = [c for c in chunks if c.get("type") == "tool_use"]
    assert len(tool_uses) == 1, (
        f"expected exactly one tool_use; got {len(tool_uses)} chunks: {chunks}"
    )
    assert tool_uses[0]["name"] == "send_line"
    assert tool_uses[0]["input"] == {"text": "echo hi"}


async def test_litellm_emits_accumulated_tool_use_on_stream_end_without_finish(monkeypatch):
    """Stream-end safety net: if the iterator exits while we have an
    accumulated tool_name but never saw any finish_reason, emit the
    tool_use anyway. Defends against providers that drop the stream-
    close signal — without this, a wedged provider that delivers all
    the tool_call data but never sends a [DONE] chunk would lose the
    tool call entirely once the chunk-timeout wrapper bailed out."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    class Func:
        def __init__(self, name=None, arguments=None):
            self.name = name
            self.arguments = arguments

    class ToolDelta:
        def __init__(self, index=0, id=None, name=None, arguments=None):
            self.index = index
            self.id = id
            self.function = Func(name, arguments)

    class Delta:
        def __init__(self, tool_calls=None):
            self.tool_calls = tool_calls

    class Choice:
        def __init__(self, delta, finish_reason=None):
            self.delta = delta
            self.finish_reason = finish_reason

    class Chunk:
        def __init__(self, choices):
            self.choices = choices

    async def fake_acompletion(**kwargs):
        async def gen():
            # Emit complete tool_call data, then end the stream WITHOUT
            # any finish_reason. Models / providers that fail to send
            # the close signal exhibit this shape.
            yield Chunk(
                [Choice(Delta(tool_calls=[ToolDelta(id="t1", name="send_line")]))],
            )
            yield Chunk(
                [
                    Choice(
                        Delta(tool_calls=[ToolDelta(arguments='{"text":"x"}')]),
                    ),
                ],
            )
            # Stream ends here — no finish_reason chunk.

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    chunks = [c async for c in client.stream(messages=[], tools=[])]
    tool_uses = [c for c in chunks if c.get("type") == "tool_use"]
    assert len(tool_uses) == 1, "stream-end safety net must emit accumulated tool"
    assert tool_uses[0]["name"] == "send_line"
    assert tool_uses[0]["input"] == {"text": "x"}


async def test_litellm_openai_dialect_wraps_tools(monkeypatch):
    """When tool_dialect='openai', LiteLLMClient must translate native Anthropic
    tool schemas ({name, description, input_schema}) into OpenAI function shape
    ({"type":"function","function":{name,description,parameters}}) so providers
    like OpenRouter/OpenAI/Ollama/LM Studio actually receive argument schemas."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        async def empty_gen():
            if False:
                yield None

        return empty_gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="openrouter/openai/gpt-4o-mini", tool_dialect="openai")
    native = [
        {
            "name": "send_keys",
            "description": "type chars",
            "input_schema": {"type": "object", "properties": {"keys": {"type": "string"}}},
        }
    ]
    async for _ in client.stream(messages=[], tools=native):
        pass

    assert captured["tools"] == [
        {
            "type": "function",
            "function": {
                "name": "send_keys",
                "description": "type chars",
                "parameters": {
                    "type": "object",
                    "properties": {"keys": {"type": "string"}},
                },
            },
        }
    ]


async def test_litellm_anthropic_dialect_is_default_and_preserves_shape(monkeypatch):
    """Default dialect stays Anthropic-native: tools pass through unchanged."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        async def empty_gen():
            if False:
                yield None

        return empty_gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    native = [{"name": "x", "description": "y", "input_schema": {"type": "object"}}]
    async for _ in client.stream(messages=[], tools=native):
        pass
    assert captured["tools"] == native


async def test_litellm_passes_include_usage_stream_option(monkeypatch):
    """Usage must ride every stream: pass `stream_options={"include_usage": True}`
    to acompletion so OpenAI-compat providers emit a final usage chunk.
    Anthropic-native streaming returns usage unconditionally, but passing the
    option is a silent no-op there — cheaper than branching on dialect."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    captured: dict = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)

        async def empty_gen():
            if False:
                yield None

        return empty_gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="x")
    async for _ in client.stream(messages=[], tools=[]):
        pass

    assert captured.get("stream_options") == {"include_usage": True}


async def test_litellm_emits_usage_chunk_from_final_chunk(monkeypatch):
    """When a streamed chunk carries a `usage` attribute (typical on the final
    chunk), LiteLLMClient must emit a `{"type": "usage", "usage": UsageStats}`
    dict so the Reasoner can attach token counts to its Decision."""
    import litellm

    from tmuxllm.llm import LiteLLMClient, UsageStats

    class UsageObj:
        input_tokens = 100
        output_tokens = 50
        cache_read_input_tokens = 40
        cache_creation_input_tokens = 10

    class Delta:
        content = None
        tool_calls = None

    class Choice:
        def __init__(self, finish_reason=None):
            self.delta = Delta()
            self.finish_reason = finish_reason

    class Chunk:
        def __init__(self, usage=None):
            self.choices = [Choice()]
            self.usage = usage

    async def fake_acompletion(**kwargs):
        async def gen():
            yield Chunk(usage=None)
            yield Chunk(usage=UsageObj())

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    usage_chunks = [
        c
        async for c in client.stream(messages=[], tools=[])
        if c.get("type") == "usage"
    ]
    assert len(usage_chunks) == 1
    u = usage_chunks[0]["usage"]
    assert isinstance(u, UsageStats)
    assert u.input_tokens == 100
    assert u.output_tokens == 50
    assert u.cache_read_tokens == 40
    assert u.cache_creation_tokens == 10


async def test_litellm_usage_from_openai_compat_prompt_tokens_details(monkeypatch):
    """OpenAI-compat providers (OpenRouter / OpenAI) expose prompt caching as
    `prompt_tokens_details.cached_tokens` rather than Anthropic's
    `cache_read_input_tokens`. The LiteLLMClient → UsageStats pipeline must
    map that through so the cache-hit metric works on the OpenAI path too,
    not just Anthropic-native."""
    import litellm

    from tmuxllm.llm import LiteLLMClient, UsageStats

    class PromptTokensDetails:
        cached_tokens = 30

    class UsageObj:
        prompt_tokens = 200
        completion_tokens = 75
        prompt_tokens_details = PromptTokensDetails()

    class Delta:
        content = None
        tool_calls = None

    class Choice:
        def __init__(self):
            self.delta = Delta()
            self.finish_reason = None

    class Chunk:
        def __init__(self, usage=None):
            self.choices = [Choice()]
            self.usage = usage

    async def fake_acompletion(**kwargs):
        async def gen():
            yield Chunk(usage=UsageObj())

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="openrouter/openai/gpt-4o-mini", tool_dialect="openai")
    usage_chunks = [
        c
        async for c in client.stream(messages=[], tools=[])
        if c.get("type") == "usage"
    ]
    assert len(usage_chunks) == 1
    u = usage_chunks[0]["usage"]
    assert isinstance(u, UsageStats)
    assert u.input_tokens == 200
    assert u.output_tokens == 75
    # The OpenAI-compat nested path populates cache_read_tokens.
    assert u.cache_read_tokens == 30
    assert u.cache_creation_tokens == 0


async def test_litellm_emits_usage_chunk_per_chunk_that_carries_usage(monkeypatch):
    """LiteLLM's Anthropic integration can attach usage to multiple chunks in
    one stream (e.g. `message_start` carries initial input_tokens, then
    `message_delta` carries the final running total). The LiteLLMClient must
    yield a usage chunk per carrier chunk so the Reasoner, which takes the
    LAST observed usage per stream call, sees the final cumulative value
    rather than the first snapshot."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    class UsageEarly:
        input_tokens = 100
        output_tokens = 0
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0

    class UsageFinal:
        input_tokens = 100
        output_tokens = 50
        cache_read_input_tokens = 0
        cache_creation_input_tokens = 0

    class Delta:
        content = None
        tool_calls = None

    class Choice:
        def __init__(self):
            self.delta = Delta()
            self.finish_reason = None

    class Chunk:
        def __init__(self, usage=None):
            self.choices = [Choice()]
            self.usage = usage

    async def fake_acompletion(**kwargs):
        async def gen():
            yield Chunk(usage=UsageEarly())
            yield Chunk(usage=UsageFinal())

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    usage_chunks = [
        c
        async for c in client.stream(messages=[], tools=[])
        if c.get("type") == "usage"
    ]
    # Both carrier chunks surface — the Reasoner decides which wins.
    assert [u["usage"].output_tokens for u in usage_chunks] == [0, 50]


async def test_reasoner_takes_last_usage_when_stream_yields_multiple(monkeypatch):
    """The "last wins within a single stream call" contract that
    _consume_stream implements. Anthropic provides usage on message_start
    (partial) and message_delta (final cumulative); picking the last is the
    only correct choice. Regression guard against a future refactor to
    "sum" semantics that would double-count the partial."""
    from tmuxllm.llm import UsageStats
    from tmuxllm.reasoner import Reasoner
    from tmuxllm.state import AgentState

    class MultiUsageLLM:
        async def stream(self, *, messages, tools):
            # Partial (as if from message_start).
            yield {
                "type": "usage",
                "usage": UsageStats(input_tokens=100, output_tokens=0),
            }
            yield {"type": "tool_use", "name": "observe", "input": {}}
            # Final cumulative (as if from message_delta).
            yield {
                "type": "usage",
                "usage": UsageStats(input_tokens=100, output_tokens=50),
            }

    async def payload() -> dict:
        return {"goal": "x"}

    state = AgentState()
    r = Reasoner(
        llm=MultiUsageLLM(), state=state, build_payload=payload, system_prompt="sys",
    )
    decision = await r.reason_once()
    assert decision.usage is not None
    # Last wins — output_tokens=50, not 0+50=50 (sum would accidentally pass).
    # Use input_tokens to distinguish: last wins = 100, sum = 200.
    assert decision.usage.input_tokens == 100
    assert decision.usage.output_tokens == 50


async def test_litellm_no_usage_chunk_when_provider_omits_usage(monkeypatch):
    """Providers that don't report usage (some local Ollama/LMStudio setups)
    must not trigger a spurious zero-filled usage chunk — absence of data is
    information. Only emit when the upstream chunk actually carries usage."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    class Delta:
        content = None
        tool_calls = None

    class Choice:
        def __init__(self):
            self.delta = Delta()
            self.finish_reason = None

    class Chunk:
        def __init__(self):
            self.choices = [Choice()]
            # No `usage` attribute at all.

    async def fake_acompletion(**kwargs):
        async def gen():
            yield Chunk()

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="ollama/qwen")
    usage_chunks = [
        c
        async for c in client.stream(messages=[], tools=[])
        if c.get("type") == "usage"
    ]
    assert usage_chunks == []


async def test_litellm_passes_through_native_anthropic_chunks(monkeypatch):
    """If the upstream already yields Anthropic-native dict chunks (e.g. from
    a test stub), LiteLLMClient should pass them through unchanged."""
    import litellm

    from tmuxllm.llm import LiteLLMClient

    async def fake_acompletion(**kwargs):
        async def gen():
            yield {"type": "text_delta", "text": "thinking"}
            yield {"type": "tool_use", "name": "observe", "input": {}}

        return gen()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    client = LiteLLMClient(model="anthropic/claude-opus-4-7")
    chunks = []
    async for c in client.stream(messages=[], tools=[]):
        chunks.append(c)

    # Native-format chunks pass through unchanged.
    assert {"type": "tool_use", "name": "observe", "input": {}} in chunks
