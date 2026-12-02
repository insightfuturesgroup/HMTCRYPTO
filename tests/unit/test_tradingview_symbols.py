"""Automatic TradingView perpetual-symbol routing is exact and fail closed."""

import pytest

from hmt_crypto.api.tradingview_symbols import resolve_tradingview_perpetual
from hmt_crypto.domain import (
    Asset,
    ContractType,
    NotionalType,
    Product,
    ProductState,
    TradingStatus,
)

pytestmark = pytest.mark.unit


def product(**changes: object) -> Product:
    btc = Asset(id=1, symbol="BTC", precision=8, minimum_precision=2)
    usd = Asset(id=2, symbol="USD", precision=8, minimum_precision=2)
    values: dict[str, object] = {
        "id": 27,
        "symbol": "BTCUSD",
        "contract_type": ContractType.PERPETUAL_FUTURES,
        "notional_type": NotionalType.VANILLA,
        "contract_value": "0.001",
        "contract_unit_currency": "BTC",
        "tick_size": "0.5",
        "state": ProductState.LIVE,
        "trading_status": TradingStatus.OPERATIONAL,
        "underlying_asset": btc,
        "quoting_asset": usd,
        "settling_asset": usd,
        "is_quanto": False,
        "only_reduce_only_orders_allowed": False,
    }
    values.update(changes)
    return Product(**values)


@pytest.mark.parametrize(
    "ticker",
    ["BINANCE:BTCUSDT.P", "BYBIT:BTCUSDC.P", "BTCUSD.P", "binance:btcusdt.p"],
)
def test_standard_perpetual_aliases_resolve_to_unique_delta_product(ticker: str) -> None:
    resolved = resolve_tradingview_perpetual(ticker, [product()])

    assert resolved.product is not None
    assert resolved.product.id == 27
    assert resolved.rejection_reason is None


@pytest.mark.parametrize(
    ("ticker", "reason"),
    [
        ("BINANCE:BTCUSDT", "automatic_symbol_not_supported"),
        ("BINANCE:BTCUSDZ2026", "automatic_symbol_not_supported"),
        ("BINANCE:BTC-USDT.P", "automatic_symbol_not_supported"),
        ("BINANCE:ETHUSDT.P", "automatic_symbol_not_found"),
    ],
)
def test_spot_dated_malformed_and_unknown_tickers_fail_closed(ticker: str, reason: str) -> None:
    resolved = resolve_tradingview_perpetual(ticker, [product()])

    assert resolved.product is None
    assert resolved.rejection_reason == reason


@pytest.mark.parametrize(
    "changes",
    [
        {"contract_type": ContractType.FUTURES},
        {"notional_type": NotionalType.INVERSE},
        {"is_quanto": True},
        {"state": ProductState.UPCOMING},
        {"trading_status": TradingStatus.DISRUPTED_CANCEL_ONLY},
        {"only_reduce_only_orders_allowed": True},
    ],
)
def test_ineligible_delta_products_are_not_automatically_selected(
    changes: dict[str, object],
) -> None:
    resolved = resolve_tradingview_perpetual("BINANCE:BTCUSDT.P", [product(**changes)])

    assert resolved.product is None
    assert resolved.rejection_reason == "automatic_symbol_not_found"


def test_multiple_eligible_products_are_rejected_as_ambiguous() -> None:
    resolved = resolve_tradingview_perpetual(
        "BINANCE:BTCUSDT.P",
        [product(), product(id=28, symbol="BTCUSD_ALT")],
    )

    assert resolved.product is None
    assert resolved.rejection_reason == "automatic_symbol_ambiguous"
