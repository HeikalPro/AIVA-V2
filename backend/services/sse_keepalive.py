"""Keep a Server-Sent Events response alive while the producer is silent.

Reverse proxies drop a response that sends no bytes for a while (nginx's
``proxy_read_timeout`` defaults to 60 seconds; aiva.goai247.com sits behind two
nginx layers). A reasoning model can think longer than that before its first token,
so without this the browser gets a bare "network error" and the backend never
finishes the answer.

While the wrapped stream is silent, an SSE comment line is sent every ``interval``
seconds. Comment lines start with ``:`` and every client ignores them: the admin UI
and the widget only read ``data:`` lines.
"""
from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator

KEEPALIVE_SECONDS = 15.0
KEEPALIVE_COMMENT = ": keepalive\n\n"


async def with_keepalive(
    stream: AsyncIterator[str],
    interval: float = KEEPALIVE_SECONDS,
) -> AsyncIterator[str]:
    """Yield ``stream``'s items unchanged, plus a keepalive comment per ``interval`` of silence.

    The pending item is never cancelled for a keepalive: the same ``__anext__`` keeps
    running until it produces. When the client disconnects (or the consumer stops
    early), the pending step is cancelled and ``stream`` is closed.
    """
    iterator = stream.__aiter__()
    pending: asyncio.Future[str] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(iterator.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield KEEPALIVE_COMMENT
                continue
            finished, pending = pending, None
            try:
                item = finished.result()
            except StopAsyncIteration:
                return
            yield item
    finally:
        if pending is not None and not pending.done():
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pending
        aclose = getattr(stream, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()
