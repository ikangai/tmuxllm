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
            FakeToolCall(name="send_keys", args={"keys": "ls\r"}),
            FakeToolCall(name="done", args={"summary": "ok", "exit_status": "success"}),
        ]
    )
    # First call
    async for _ in fake.stream(messages=[], tools=[]):
        pass
    assert fake.last_tool_call.name == "send_keys"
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
