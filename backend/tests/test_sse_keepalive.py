"""with_keepalive: SSE comments during silence, items unchanged, clean shutdown."""
from __future__ import annotations

import asyncio

import pytest

from backend.services.sse_keepalive import KEEPALIVE_COMMENT, with_keepalive

TICK = 0.05


async def slow_stream(delays: list[float], log: list[str] | None = None):
    try:
        for i, delay in enumerate(delays):
            await asyncio.sleep(delay)
            yield f"data: {i}\n\n"
    finally:
        if log is not None:
            log.append("closed")


@pytest.mark.asyncio
async def test_fast_stream_passes_through_without_keepalives():
    out = [item async for item in with_keepalive(slow_stream([0, 0, 0]), interval=TICK)]
    assert out == ["data: 0\n\n", "data: 1\n\n", "data: 2\n\n"]


@pytest.mark.asyncio
async def test_silence_is_filled_with_comments_and_the_item_still_arrives():
    out = [item async for item in with_keepalive(slow_stream([TICK * 3.5, 0]), interval=TICK)]
    assert out[-2:] == ["data: 0\n\n", "data: 1\n\n"]
    keepalives = out[:-2]
    assert 2 <= len(keepalives) <= 4 and set(keepalives) == {KEEPALIVE_COMMENT}
    assert KEEPALIVE_COMMENT.startswith(":") and KEEPALIVE_COMMENT.endswith("\n\n")


@pytest.mark.asyncio
async def test_errors_from_the_stream_propagate():
    async def failing():
        yield "data: 0\n\n"
        await asyncio.sleep(TICK * 1.5)
        raise RuntimeError("model blew up")

    out: list[str] = []
    with pytest.raises(RuntimeError, match="model blew up"):
        async for item in with_keepalive(failing(), interval=TICK):
            out.append(item)
    assert out[0] == "data: 0\n\n" and KEEPALIVE_COMMENT in out


@pytest.mark.asyncio
async def test_consumer_leaving_early_closes_the_stream():
    log: list[str] = []
    wrapped = with_keepalive(slow_stream([TICK * 10, 0], log), interval=TICK)
    assert await wrapped.__anext__() == KEEPALIVE_COMMENT
    await wrapped.aclose()  # what Starlette does when the client disconnects
    assert log == ["closed"]


@pytest.mark.asyncio
async def test_cancelled_consumer_closes_the_stream():
    log: list[str] = []

    async def consume():
        async for _ in with_keepalive(slow_stream([10], log), interval=10):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(TICK)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert log == ["closed"]
