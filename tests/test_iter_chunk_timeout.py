"""Tests for _iter_with_chunk_timeout — defends against streaming
providers that don't terminate their local async iterator after the
response is complete.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest

from tmuxllm.llm import _iter_with_chunk_timeout


async def _seq_then_hang(items: list, hang_after: int) -> AsyncIterator:
    """Yield `items[:hang_after]` quickly, then sleep forever before the
    next chunk — simulating a stream that completed its response but
    didn't close the iterator."""
    for i in items[:hang_after]:
        yield i
    # Wait far longer than any reasonable timeout. The iterator should
    # be terminated by the chunk-timeout wrapper before this resolves.
    await asyncio.sleep(3600)
    for i in items[hang_after:]:  # never reached
        yield i


async def _natural_seq(items: list) -> AsyncIterator:
    """Yield items, then end naturally — the happy path."""
    for i in items:
        yield i


@pytest.mark.asyncio
async def test_chunk_timeout_terminates_when_stream_hangs_after_response():
    """The original incident: provider sends N chunks then hangs. Wrapper
    must end iteration after `timeout_s` of inactivity."""
    received = []
    async for chunk in _iter_with_chunk_timeout(
        _seq_then_hang(["a", "b", "c"], hang_after=2),
        chunk_timeout_s=0.1,
    ):
        received.append(chunk)
    # Got the chunks that arrived before the hang; iteration ended
    # cleanly without raising.
    assert received == ["a", "b"]


@pytest.mark.asyncio
async def test_chunk_timeout_passes_full_stream_when_no_hang():
    """Happy path: every chunk arrives within the timeout window. The
    wrapper must yield all chunks and end naturally."""
    received = []
    async for chunk in _iter_with_chunk_timeout(
        _natural_seq([1, 2, 3, 4]),
        chunk_timeout_s=1.0,
    ):
        received.append(chunk)
    assert received == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_chunk_timeout_none_disables():
    """Both timeouts None must yield chunks without the asyncio.wait_for
    machinery — callers who know they'll never see this hang shape
    can skip the per-chunk wrapping cost."""
    received = []
    async for chunk in _iter_with_chunk_timeout(
        _natural_seq(["x", "y"]),
        chunk_timeout_s=None,
        total_timeout_s=None,
    ):
        received.append(chunk)
    assert received == ["x", "y"]


@pytest.mark.asyncio
async def test_total_timeout_terminates_under_keepalive_chunks():
    """The chunk-timeout sibling: a stream that emits a chunk fast
    enough that the per-chunk timer never fires. The absolute total-
    stream cap must catch it. This is exactly the failure mode
    suspected when a real LLM call hung past the per-chunk timeout."""

    async def keepalive_forever() -> AsyncIterator:
        while True:
            yield "keepalive"
            await asyncio.sleep(0.05)

    received = []
    async for chunk in _iter_with_chunk_timeout(
        keepalive_forever(),
        chunk_timeout_s=1.0,
        total_timeout_s=0.3,
    ):
        received.append(chunk)
    # Got several keepalive chunks then bailed at the absolute cap.
    assert received, "should have received at least one chunk"
    assert all(c == "keepalive" for c in received)
