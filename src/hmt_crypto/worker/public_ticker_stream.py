"""Credential-free Delta India public ticker WebSocket ingestion with REST fallback."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from websockets.asyncio.client import connect as websocket_connect

from hmt_crypto.api.settings import ControlRuntimeSettings
from hmt_crypto.config import ExecutionMode
from hmt_crypto.errors import ExchangeProtocolError
from hmt_crypto.exchange.delta.catalog_models import CatalogSnapshot
from hmt_crypto.exchange.delta.endpoints import get_delta_endpoints
from hmt_crypto.exchange.delta.websocket_codec import (
    decode_ws_object,
    encode_enable_heartbeat,
    encode_subscribe,
)
from hmt_crypto.exchange.delta.websocket_contracts import (
    WsChannel,
    WsPlane,
    require_delta_ws_endpoint,
)
from hmt_crypto.exchange.delta.websocket_public_parser_support import PublicParseContext
from hmt_crypto.exchange.delta.websocket_public_parsers import DeltaPublicFrameParser
from hmt_crypto.exchange.delta.websocket_subscriptions import (
    WsSubscription,
    desired_subscriptions,
    parse_subscriptions_ack,
)
from hmt_crypto.fast_path import MARKET_CHANNEL, publish_json
from hmt_crypto.logging import get_logger
from hmt_crypto.market_data.contracts import (
    L1Observation,
    MarkObservation,
    PublicTradeObservation,
    TickerObservation,
)
from hmt_crypto.persistence.db import Database
from hmt_crypto.persistence.models import MarketQuote
from hmt_crypto.worker.quote_projection import PublicQuote, QuoteProjection

_MAX_FRAME_BYTES = 16 * 1024 * 1024
_SYMBOLS_PER_CONNECTION = 100
_QUEUE_LIMIT = 10_000
_COALESCE_SECONDS = 0.1
# Redis carries sub-second UI updates. PostgreSQL is the durable recovery
# checkpoint, not the browser transport, so avoid rewriting the full catalogue
# redundantly while the fast path is healthy.
# Database-backed admission treats quotes older than 15 seconds as stale. Leave
# one second of scheduling headroom while ensuring the REST poller and public
# stream share a single durable-checkpoint clock.
DATABASE_CHECKPOINT_SECONDS = 14.0
_ConnectFactory = Callable[..., Any]


@dataclass
class QuotePersistenceCoordinator:
    """Serialize producers and suppress duplicate full-catalogue checkpoints."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_checkpoint: float | None = None

    def is_due(self, *, now: float, interval: float) -> bool:
        return self.last_checkpoint is None or now - self.last_checkpoint >= interval

    def mark_complete(self, *, now: float) -> None:
        self.last_checkpoint = now


def _coalesce_latest(rows: list[TickerObservation]) -> list[TickerObservation]:
    """Keep only the newest queued observation for each Delta product."""

    latest: dict[int, TickerObservation] = {}
    for row in rows:
        latest[row.product_id] = row
    return [latest[product_id] for product_id in sorted(latest)]


async def _persist_batch(
    database: Database,
    runtime: ControlRuntimeSettings,
    rows: list[TickerObservation],
    persistence: QuotePersistenceCoordinator,
    *,
    checkpoint_interval: float,
) -> bool:
    latest = {row.product_id: row for row in rows}
    updated = datetime.now(UTC)
    async with persistence.lock:
        checkpoint_time = time.monotonic()
        if not persistence.is_due(now=checkpoint_time, interval=checkpoint_interval):
            return False
        async with database.transaction() as session:
            insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
            quote_values = [
                {
                    "id": uuid4(),
                    "region": "india",
                    "environment": runtime.delta_env.value,
                    "product_id": ticker.product_id,
                    "symbol": ticker.symbol,
                    "mark_price": None if ticker.mark_price is None else str(ticker.mark_price),
                    "spot_price": None if ticker.spot_price is None else str(ticker.spot_price),
                    "best_bid": None if ticker.best_bid is None else str(ticker.best_bid),
                    "best_ask": None if ticker.best_ask is None else str(ticker.best_ask),
                    "observed_at": ticker.source.observed_at,
                    "updated_at": updated,
                }
                for ticker in sorted(latest.values(), key=lambda item: item.product_id)
            ]
            if quote_values:
                statement = insert(MarketQuote).values(quote_values)
                statement = statement.on_conflict_do_update(
                    index_elements=["region", "environment", "product_id"],
                    set_={
                        "symbol": statement.excluded.symbol,
                        "mark_price": statement.excluded.mark_price,
                        "spot_price": statement.excluded.spot_price,
                        "best_bid": statement.excluded.best_bid,
                        "best_ask": statement.excluded.best_ask,
                        "observed_at": statement.excluded.observed_at,
                        "updated_at": statement.excluded.updated_at,
                    },
                )
                await session.execute(statement)
        persistence.mark_complete(now=checkpoint_time)
        return True


async def _consume(
    database: Database,
    runtime: ControlRuntimeSettings,
    queue: asyncio.Queue[PublicQuote],
    persistence: QuotePersistenceCoordinator,
    stop: asyncio.Event,
) -> None:
    logger = get_logger("worker.market.websocket")
    durable_latest: dict[int, TickerObservation] = {}
    projection = QuoteProjection()
    while not stop.is_set():
        try:
            first = await asyncio.wait_for(queue.get(), timeout=1)
        except TimeoutError:
            continue
        pending = [first]
        deadline = asyncio.get_running_loop().time() + _COALESCE_SECONDS
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                pending.append(await asyncio.wait_for(queue.get(), timeout=remaining))
            except TimeoutError:
                break
        batch = _coalesce_latest([row for row in pending if isinstance(row, TickerObservation)])
        durable_latest.update({ticker.product_id: ticker for ticker in batch})
        try:
            quotes = projection.patches(pending)
            redis_available = True
            try:
                await publish_json(MARKET_CHANNEL, {"quotes": quotes})
            except Exception:
                redis_available = False
                logger.warning("public_market_fast_path_unavailable")
            checkpoint_interval = DATABASE_CHECKPOINT_SECONDS if redis_available else 1.0
            database_checkpoint = False
            if durable_latest:
                database_checkpoint = await _persist_batch(
                    database,
                    runtime,
                    list(durable_latest.values()),
                    persistence,
                    checkpoint_interval=checkpoint_interval,
                )
            logger.info(
                "public_market_batch_published",
                observation_count=len(pending),
                product_count=len(quotes),
                database_checkpoint=database_checkpoint,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.error("public_ticker_batch_failed")


async def _connection(
    *,
    endpoint_url: str,
    snapshot: CatalogSnapshot,
    snapshot_id: UUID,
    symbols: tuple[str, ...],
    queue: asyncio.Queue[PublicQuote],
    stop: asyncio.Event,
    connect_factory: _ConnectFactory,
    fast_symbols: tuple[str, ...] = (),
) -> None:
    logger = get_logger("worker.market.websocket")
    subscription = WsSubscription.for_channel(WsChannel.TICKER, symbols=symbols)
    entries = [subscription]
    if fast_symbols:
        entries.extend(
            [
                WsSubscription.for_channel(WsChannel.OB_L1, symbols=fast_symbols),
                WsSubscription.for_channel(WsChannel.TRADES, symbols=fast_symbols),
                WsSubscription.for_channel(WsChannel.MARK_PRICE, symbols=fast_symbols),
            ]
        )
    expected = desired_subscriptions(revision=1, entries=tuple(entries))
    parser = DeltaPublicFrameParser()
    backoff = 1
    rejected_frames = 0
    while not stop.is_set():
        generation = uuid4()
        sequence = 1
        stage = "connect"
        try:
            async with connect_factory(
                endpoint_url,
                max_size=_MAX_FRAME_BYTES,
                open_timeout=10,
                close_timeout=5,
                ping_interval=None,
            ) as socket:
                stage = "subscribe"
                await socket.send(encode_subscribe(expected.entries))
                await socket.send(encode_enable_heartbeat())
                accepted = False
                while not stop.is_set():
                    stage = "receive"
                    frame = await asyncio.wait_for(socket.recv(), timeout=30)
                    stage = "decode"
                    message = decode_ws_object(
                        frame,
                        max_bytes=_MAX_FRAME_BYTES,
                        stream_label="public",
                    )
                    message_type = message.get("type")
                    if message_type in {"heartbeat", "pong"}:
                        continue
                    if message_type == "subscriptions":
                        stage = "subscription_ack"
                        parse_subscriptions_ack(message, expected=expected)
                        accepted = True
                        logger.info("public_ticker_subscribed", symbol_count=len(symbols))
                        continue
                    if not accepted:
                        raise RuntimeError(
                            "public data arrived before subscription acknowledgement"
                        )
                    context = PublicParseContext(
                        catalogue=snapshot,
                        catalogue_snapshot_id=snapshot_id,
                        connection_generation=generation,
                        local_sequence_start=sequence,
                        received_at=datetime.now(UTC),
                        spot_asset_ids={},
                    )
                    try:
                        stage = "parse"
                        outcomes = parser.parse(message, context=context)
                    except ExchangeProtocolError:
                        rejected_frames += 1
                        if rejected_frames == 1 or rejected_frames % 100 == 0:
                            logger.warning(
                                "public_ticker_frame_rejected",
                                channel=message_type
                                if isinstance(message_type, str)
                                else "unknown",
                                rejected_count=rejected_frames,
                            )
                        continue
                    sequence += len(outcomes)
                    for outcome in outcomes:
                        if isinstance(
                            outcome,
                            (
                                TickerObservation,
                                L1Observation,
                                PublicTradeObservation,
                                MarkObservation,
                            ),
                        ):
                            stage = "enqueue"
                            await asyncio.wait_for(queue.put(outcome), timeout=2)
                    if outcomes:
                        backoff = 1
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "public_ticker_reconnect",
                backoff_seconds=backoff,
                failure_stage=stage,
                error_type=type(error).__name__,
            )
        try:
            await asyncio.wait_for(stop.wait(), timeout=backoff)
        except TimeoutError:
            backoff = min(backoff * 2, 30)


async def run_public_ticker_stream(
    runtime: ControlRuntimeSettings,
    snapshot: CatalogSnapshot,
    database: Database,
    *,
    stop: asyncio.Event,
    persistence: QuotePersistenceCoordinator,
    connect_factory: _ConnectFactory = websocket_connect,
) -> None:
    """Supervise chunked ticker subscriptions and durable quote publication."""
    endpoints = get_delta_endpoints(runtime.delta_region, runtime.delta_env)
    endpoint = require_delta_ws_endpoint(
        endpoints,
        plane=WsPlane.PUBLIC,
        mode=ExecutionMode.LIVE,
    )
    symbols = tuple(
        sorted(
            product.symbol
            for product in snapshot.products
            if product.symbol and product.state.value == "live"
        )
    )
    if not symbols:
        raise ValueError("public ticker stream requires a nonempty live catalogue")
    chunks = tuple(
        symbols[index : index + _SYMBOLS_PER_CONNECTION]
        for index in range(0, len(symbols), _SYMBOLS_PER_CONNECTION)
    )
    fast_symbols = {
        product.symbol
        for product in snapshot.products
        if product.state.value == "live"
        and product.contract_type.value in ("perpetual_futures", "futures")
    }
    queue: asyncio.Queue[PublicQuote] = asyncio.Queue(maxsize=_QUEUE_LIMIT)
    snapshot_id = uuid4()
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(_consume(database, runtime, queue, persistence, stop))
        for chunk in chunks:
            tasks.create_task(
                _connection(
                    endpoint_url=endpoint.url,
                    snapshot=snapshot,
                    snapshot_id=snapshot_id,
                    symbols=chunk,
                    fast_symbols=tuple(symbol for symbol in chunk if symbol in fast_symbols),
                    queue=queue,
                    stop=stop,
                    connect_factory=connect_factory,
                )
            )


__all__ = [
    "DATABASE_CHECKPOINT_SECONDS",
    "QuotePersistenceCoordinator",
    "run_public_ticker_stream",
]
