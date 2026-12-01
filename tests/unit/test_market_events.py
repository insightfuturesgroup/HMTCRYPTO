import asyncio

import pytest

from hmt_crypto.api.market_events import market_events


@pytest.mark.asyncio
async def test_market_events_reconnects_to_fast_path_after_outage():
    attempts = 0

    async def snapshot():
        return {"products": []}

    async def connected():
        return False

    async def subscribe():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ConnectionError("private server diagnostics")
        yield {"quotes": [{"productId": 1, "markPrice": "10"}]}

    failed = [frame async for frame in market_events(snapshot, subscribe, connected)]
    assert failed[0] == "retry: 5000\n\n"
    assert "market-status" in failed[-1]
    assert all("private server diagnostics" not in frame for frame in failed)
    recovered = [frame async for frame in market_events(snapshot, subscribe, connected)]
    assert '"markPrice":"10"' in recovered[-1]
    assert attempts == 2


@pytest.mark.asyncio
async def test_market_events_propagates_cancellation():
    async def snapshot():
        return {"products": []}

    async def connected():
        return False

    async def subscribe():
        raise asyncio.CancelledError
        yield {}

    with pytest.raises(asyncio.CancelledError):
        async for _ in market_events(snapshot, subscribe, connected):
            pass
