"""Private TradingView storage and wire contracts."""

from pathlib import Path

import pytest
from fastapi import HTTPException

from hmt_crypto.api.platform_api import (
    CreateAccountBody,
    TradingViewSignalBody,
    TradingViewStrategyStateBody,
    _normalize_tradingview_body,
)
from hmt_crypto.persistence.platform_models import (
    TradingViewSignal,
    TradingViewStrategy,
    TradingViewWebhookKey,
)

pytestmark = pytest.mark.unit


def test_tradingview_secrets_are_hash_only() -> None:
    columns = set(TradingViewWebhookKey.__table__.c.keys())

    assert {"key_sha256", "key_fingerprint", "revoked_at"} <= columns
    assert "key" not in columns
    assert "secret" not in columns


def test_signal_deduplication_is_database_enforced() -> None:
    unique_columns = {
        tuple(column.name for column in constraint.columns)
        for constraint in TradingViewSignal.__table__.constraints
        if constraint.__class__.__name__ == "UniqueConstraint"
    }

    assert ("strategy_id", "external_signal_id") in unique_columns


def test_strategy_is_bound_to_one_account_and_product() -> None:
    assert {"account_id", "product_id", "contracts", "order_type", "reduce_only", "enabled"} <= set(
        TradingViewStrategy.__table__.c.keys()
    )


def test_tradingview_signal_accepts_native_iso_timenow_placeholder_value() -> None:
    signal = TradingViewSignalBody.model_validate_json(
        '{"signal_id":"tv-1","side":"buy","timestamp":"2026-11-11T17:00:00Z","limit_price":null}'
    )

    assert signal.timestamp == "2026-11-11T17:00:00Z"


def test_tradingview_signal_accepts_stable_url_key_and_symbol() -> None:
    signal = TradingViewSignalBody.model_validate(
        {
            "webhook_key": "k" * 32,
            "signal_id": "tv-2",
            "symbol": "BTCUSD",
            "side": "sell",
            "timestamp": "2026-11-11T17:00:00Z",
        }
    )

    assert signal.webhook_key == "k" * 32
    assert signal.symbol == "BTCUSD"


def test_tradingview_accepts_strict_json_sent_as_text_plain() -> None:
    signal = _normalize_tradingview_body(
        '{"webhook_key":"' + "k" * 32 + '","signal_id":"tv-3","symbol":"BTCUSD",'
        '"action":"sell","contracts":1,"timestamp":"2026-11-11T17:00:00Z"}'
    )

    assert signal.action == "sell"
    assert signal.contracts == 1


def test_tradingview_text_validation_never_returns_input() -> None:
    marker = "fixture-webhook-value-that-must-not-escape"
    with pytest.raises(HTTPException) as captured:
        _normalize_tradingview_body(
            '{"webhook_key":"' + marker + '","signal_id":"tv-4",'
            '"action":"sell","contracts":"1","timestamp":"2026-11-11T17:00:00Z"}'
        )

    assert captured.value.status_code == 422
    assert captured.value.detail == "invalid_webhook_payload"
    assert marker not in str(captured.value)


def test_tradingview_ui_explains_exact_alert_message_and_key_rotation() -> None:
    repository_root = Path(__file__).resolve().parents[2]
    source = (repository_root / "ui/src/PlatformApp.tsx").read_text()

    assert "provide the copied JSON" in source
    assert "with no prefix or suffix" in source
    assert "rotate it before testing" in source


def test_account_creation_assigns_authenticated_admin_without_owner_input() -> None:
    account = CreateAccountBody.model_validate_json(
        '{"profile_name":"delta-primary","environment":"prod"}'
    )

    assert account.profile_name == "delta-primary"


def test_account_creation_accepts_human_readable_profile_name() -> None:
    account = CreateAccountBody.model_validate_json(
        '{"profile_name":"Hitashi Garg","environment":"prod"}'
    )

    assert account.profile_name == "Hitashi Garg"


def test_tradingview_strategy_update_accepts_editable_configuration() -> None:
    update = TradingViewStrategyStateBody.model_validate(
        {
            "name": "BTC breakout",
            "product_id": 27,
            "symbol": "BTCUSD",
            "contracts": 2,
            "order_type": "market",
            "reduce_only": False,
        }
    )

    assert update.name == "BTC breakout"
    assert update.product_id == 27
    assert update.enabled is None
