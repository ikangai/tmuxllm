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
