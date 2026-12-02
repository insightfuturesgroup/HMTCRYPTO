import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from hmt_crypto.market_data.contracts import (
    L1Observation,
    MarkObservation,
    PublicTradeObservation,
    TickerObservation,
)
from hmt_crypto.market_data.primitives import MarketSource
from hmt_crypto.worker.quote_projection import QuoteProjection

NOW = datetime(2026, 12, 1, 12, tzinfo=UTC)


def source(channel, seconds=0):
    return MarketSource(
        region="india",
        environment="prod",
        connection_generation=UUID("10000000-0000-4000-8000-000000000001"),
        local_sequence=1,
        catalogue_snapshot_id=UUID("20000000-0000-4000-8000-000000000002"),
        channel=channel,
        symbol="BTCUSD",
        venue_sequence=None,
        observed_at=NOW + timedelta(seconds=seconds),
    )


def trade(seconds=0, price="100.123456789012345678"):
    return PublicTradeObservation(
        source=source("trades", seconds),
        product_id=1,
        symbol="BTCUSD",
        price=Decimal(price),
        size=1,
        buyer_role="m",
        trade_at=NOW + timedelta(seconds=seconds),
    )


def book(seconds=0):
    return L1Observation(
        source=source("ob_l1", seconds),
        product_id=1,
        symbol="BTCUSD",
        ask_price=Decimal("102"),
        bid_price=Decimal("101"),
        ask_size=1,
        bid_size=1,
        last_update_at=NOW + timedelta(seconds=seconds),
    )


def test_price_families_coalesce_independently_and_preserve_precision():
    projection = QuoteProjection()
    rows = projection.patches(
        [
            trade(),
            book(1),
            MarkObservation(
                source=source("mark_price", 2),
                product_id=1,
                symbol="BTCUSD",
                price=Decimal("100.5"),
            ),
        ]
    )
    assert len(rows) == 1
    assert rows[0]["lastPrice"] == "100.123456789012345678"
    assert rows[0]["markPrice"] == "100.5"
    assert rows[0]["bestBid"] == "101"
    assert rows[0]["lastTradeAt"] == NOW.isoformat()
    assert rows[0]["bookObservedAt"] == (NOW + timedelta(seconds=1)).isoformat()


def test_slow_ticker_cannot_overwrite_dedicated_mark_or_book():
    projection = QuoteProjection()
    projection.patches(
        [
            book(),
            MarkObservation(
                source=source("mark_price"), product_id=1, symbol="BTCUSD", price=Decimal("100")
            ),
        ]
    )
    rows = projection.patches(
        [
            TickerObservation(
                source=source("ticker", 5),
                product_id=1,
                symbol="BTCUSD",
                mark_price=Decimal("90"),
                best_bid=Decimal("89"),
                best_ask=Decimal("91"),
            )
        ]
    )
    assert "markPrice" not in rows[0]
    assert "bestBid" not in rows[0]
    assert "lastPrice" not in rows[0]


def test_old_trade_is_ignored_and_book_does_not_refresh_trade_age():
    projection = QuoteProjection()
    projection.patches([trade(2)])
    assert projection.patches([trade(1)]) == []
    rows = projection.patches([book(3)])
    assert "lastTradeAt" not in rows[0]


def test_delayed_orderbook_cannot_move_prices_backwards():
    projection = QuoteProjection()
    projection.patches([book(3)])
    delayed = replace(book(4), last_update_at=NOW)
    assert projection.patches([delayed]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_ticker", [False, True])
async def test_fast_quotes_publish_without_changing_durable_ticker_authority(
    monkeypatch, with_ticker
):
    from hmt_crypto.worker import public_ticker_stream as stream

    stop = asyncio.Event()
    queue = asyncio.Queue()
    await queue.put(trade())
    await queue.put(book())
    ticker = TickerObservation(
        source=source("ticker"), product_id=1, symbol="BTCUSD", mark_price=Decimal("99")
    )
    if with_ticker:
        await queue.put(ticker)
    emitted = []

    async def publish(channel, payload):
        emitted.append((channel, payload))
        stop.set()

    persist = AsyncMock()
    monkeypatch.setattr(stream, "publish_json", publish)
    monkeypatch.setattr(stream, "_persist_batch", persist)
    persistence = stream.QuotePersistenceCoordinator()
    await stream._consume(None, None, queue, persistence, stop)
    assert emitted[0][0] == stream.MARKET_CHANNEL
    quote = emitted[0][1]["quotes"][0]
    assert quote["lastPrice"] == "100.123456789012345678"
    assert quote["bestBid"] == "101"
    if with_ticker:
        assert persist.await_args.args[2] == [ticker]
        assert persist.await_args.args[3] is persistence
        assert persist.await_args.kwargs["checkpoint_interval"] == (
            stream.DATABASE_CHECKPOINT_SECONDS
        )
    else:
        persist.assert_not_awaited()
