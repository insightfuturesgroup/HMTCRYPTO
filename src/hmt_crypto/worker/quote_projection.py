"""Display-only fast quote patches; no order-admission or durable-price authority."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from hmt_crypto.market_data.contracts import (
    L1Observation,
    MarkObservation,
    PublicTradeObservation,
    TickerObservation,
)

PublicQuote = TickerObservation | L1Observation | MarkObservation | PublicTradeObservation


class QuoteProjection:
    """Coalesce each price family independently without erasing other channels."""

    def __init__(self) -> None:
        self._times: dict[tuple[int, str], datetime] = {}
        self._dedicated: set[tuple[int, str]] = set()

    def patches(self, rows: list[PublicQuote]) -> list[dict[str, Any]]:
        patches: dict[int, dict[str, Any]] = {}
        for row in rows:
            at = row.source.observed_at
            groups: list[tuple[str, datetime, dict[str, Any]]] = []
            if isinstance(row, PublicTradeObservation):
                groups.append(
                    (
                        "trade",
                        row.trade_at,
                        {"lastPrice": str(row.price), "lastTradeAt": row.trade_at.isoformat()},
                    )
                )
            elif isinstance(row, L1Observation):
                groups.append(
                    (
                        "book",
                        row.last_update_at,
                        {
                            "bestBid": str(row.bid_price),
                            "bestAsk": str(row.ask_price),
                            "bookObservedAt": at.isoformat(),
                        },
                    )
                )
            elif isinstance(row, MarkObservation):
                groups.append(
                    ("mark", at, {"markPrice": str(row.price), "markObservedAt": at.isoformat()})
                )
            else:
                if row.mark_price is not None:
                    groups.append(
                        (
                            "mark",
                            at,
                            {"markPrice": str(row.mark_price), "markObservedAt": at.isoformat()},
                        )
                    )
                if row.best_bid is not None and row.best_ask is not None:
                    groups.append(
                        (
                            "book",
                            at,
                            {
                                "bestBid": str(row.best_bid),
                                "bestAsk": str(row.best_ask),
                                "bookObservedAt": at.isoformat(),
                            },
                        )
                    )
                patch = patches.setdefault(
                    row.product_id, {"productId": row.product_id, "symbol": row.symbol}
                )
                patch.update(observedAt=at.isoformat(), quoteFresh=True)
                if row.spot_price is not None:
                    patch["spotPrice"] = str(row.spot_price)
            for group, stamp, values in groups:
                key = (row.product_id, group)
                dedicated = not isinstance(row, TickerObservation)
                if not dedicated and key in self._dedicated:
                    continue
                # Dedicated channels supersede their slow ticker bootstrap.
                if (not dedicated or key in self._dedicated) and stamp < self._times.get(
                    key, stamp
                ):
                    continue
                self._times[key] = stamp
                if dedicated:
                    self._dedicated.add(key)
                patches.setdefault(
                    row.product_id, {"productId": row.product_id, "symbol": row.symbol}
                ).update(values)
        return [patches[key] for key in sorted(patches)]
