"""Market SSE delivery with bounded reconnect instead of permanent polling fallback."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any


async def market_events(
    snapshot: Callable[[], Awaitable[dict[str, Any]]],
    subscribe: Callable[[], AsyncIterator[dict[str, Any]]],
    disconnected: Callable[[], Awaitable[bool]],
) -> AsyncIterator[str]:
    # EventSource waits five seconds before reconnecting after an outage.
    yield "retry: 5000\n\n"
    initial = await snapshot()
    yield "event: market\ndata: " + json.dumps(initial, separators=(",", ":")) + "\n\n"
    try:
        async for payload in subscribe():
            if await disconnected():
                return
            yield "event: market\ndata: " + json.dumps(payload, separators=(",", ":")) + "\n\n"
    except asyncio.CancelledError:
        raise
    except Exception:
        # No raw diagnostics: closing prompts a fresh Redis subscription on reconnect.
        yield 'event: market-status\ndata: {"state":"reconnecting"}\n\n'
