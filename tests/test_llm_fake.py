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
