"""Fail-closed TradingView ticker resolution for Delta perpetuals."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from hmt_crypto.domain import Product
from hmt_crypto.domain.enums import ContractType, NotionalType, ProductState, TradingStatus

_PERPETUAL_TICKER = re.compile(r"^(?:[A-Z0-9_]+:)?(?P<base>[A-Z0-9]+?)(?P<quote>USDT|USDC|USD)\.P$")


@dataclass(frozen=True, slots=True)
class PerpetualResolution:
    """A unique eligible Delta product, or a safe rejection reason."""

    product: Product | None
    rejection_reason: str | None


def resolve_tradingview_perpetual(
    tradingview_symbol: str, products: Iterable[Product]
) -> PerpetualResolution:
    """Resolve a standard TradingView perpetual ticker without guessing expiry."""

    match = _PERPETUAL_TICKER.fullmatch(tradingview_symbol.strip().upper())
    if match is None:
        return PerpetualResolution(None, "automatic_symbol_not_supported")
    base = match.group("base")
    candidates = [
        product
        for product in products
        if product.contract_type is ContractType.PERPETUAL_FUTURES
        and product.notional_type is NotionalType.VANILLA
        and not product.is_quanto
        and product.underlying_asset.symbol.upper() == base
        and product.quoting_asset.symbol.upper() == "USD"
        and product.contract_unit_currency.upper() == base
        and product.state is ProductState.LIVE
        and product.trading_status is TradingStatus.OPERATIONAL
        and not product.only_reduce_only_orders_allowed
    ]
    if len(candidates) == 1:
        return PerpetualResolution(candidates[0], None)
    reason = "automatic_symbol_not_found" if not candidates else "automatic_symbol_ambiguous"
    return PerpetualResolution(None, reason)


__all__ = ["PerpetualResolution", "resolve_tradingview_perpetual"]
