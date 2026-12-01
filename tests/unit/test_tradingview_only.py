from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from pydantic import SecretStr

from hmt_crypto.api.platform_api import install_platform_routes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/trading/previews",
        "/api/v1/trading/intents",
        "/api/v1/gtt",
        "/api/v1/trading/actions",
    ],
)
async def test_tradingview_only_blocks_manual_admission_before_database_access(monkeypatch, path):
    import hmt_crypto.api.platform_api as module

    monkeypatch.setattr(module, "SupabaseAuthGateway", Mock())
    monkeypatch.setattr(module, "AwsDeltaSecretStore", Mock())
    settings = SimpleNamespace(
        multi_user_enabled=True,
        supabase_url="https://example.test",
        supabase_publishable_key=SecretStr("fake"),
        supabase_secret_key=SecretStr("fake"),
        aws_region="ap-south-1",
        delta_secret_prefix="fake",
        tradingview_only=True,
        private_read_only=False,
    )
    database = Mock()
    app = FastAPI()
    install_platform_routes(app, settings=settings, database=database)
    route = next(route for route in app.routes if route.path == path and "POST" in route.methods)
    with pytest.raises(HTTPException) as exc:
        await route.endpoint(body=SimpleNamespace(action="modify"), request=None)
    assert exc.value.status_code == 409
    assert exc.value.detail == "manual_trading_disabled"
    assert database.mock_calls == []
