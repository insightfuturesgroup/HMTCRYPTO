"""Invitation-only multi-user API composition for Phase 1."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import secrets
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import and_, desc, func, literal, or_, select
from sqlalchemy import delete as sql_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from hmt_crypto.api.delta_reconciliation import (
    ReconciliationReadError,
    read_private_reconciliation,
)
from hmt_crypto.api.delta_verification import (
    DeltaIdentityEvidence,
    DeltaVerificationRejected,
    DeltaVerificationUnavailable,
    verify_delta_credentials,
)
from hmt_crypto.api.infrastructure_control import (
    AwsEc2Control,
    InfrastructureControlUnavailable,
)
from hmt_crypto.api.live_order_admission import (
    InsufficientAvailableBalanceError,
    LiveOrderAdmissionError,
    ensure_sufficient_available_balance,
    evaluate_order_sizing,
    position_notional,
    projected_position_contracts,
)
from hmt_crypto.api.live_submission import (
    LiveSubmissionTransitionError,
    SubmissionFence,
    make_live_client_order_id,
    require_transition,
    submission_event_sha256,
)
from hmt_crypto.api.market_events import market_events
from hmt_crypto.api.platform_auth import (
    AuthenticationRejected,
    AuthenticationUnavailable,
    SupabaseAuthGateway,
)
from hmt_crypto.api.safe_stop import safe_to_stop
from hmt_crypto.api.secret_store import AwsDeltaSecretStore
from hmt_crypto.api.settings import ControlApiSettings
from hmt_crypto.api.tradingview_symbols import resolve_tradingview_perpetual
from hmt_crypto.domain import Product
from hmt_crypto.fast_path import (
    ACCOUNT_CHANNEL,
    MARKET_CHANNEL,
    ORDER_CHANNEL,
    publish_json,
    subscribe_json,
)
from hmt_crypto.live_qualification_policy import (
    LIVE_QUALIFICATION_WINDOW_HOURS,
)
from hmt_crypto.logging import get_logger
from hmt_crypto.persistence.db import Database
from hmt_crypto.persistence.errors import PersistenceError
from hmt_crypto.persistence.models import (
    Account,
    AccountAssignment,
    AccountLiveControl,
    AccountRiskPolicy,
    ApplicationSetting,
    CatalogueProduct,
    CatalogueSnapshot,
    CredentialSecretReference,
    CredentialVersion,
    CryptoContractSetting,
    GttOrder,
    LiveOrderAction,
    LiveOrderIntent,
    LiveOrderPreview,
    LiveOrderSubmission,
    LiveOrderSubmissionEvent,
    LiveQualificationEvidence,
    MarketQuote,
    PlatformAuditEvent,
    PlatformLiveControl,
    PlatformNotification,
    PlatformSession,
    PlatformUser,
    PrivateReconciliationSnapshot,
    PrivateStreamEvidence,
    PrivateWorkerLease,
    TradingViewConfiguration,
    TradingViewConfigurationAccount,
    TradingViewSignal,
    TradingViewStrategy,
    TradingViewSymbolMapping,
    TradingViewWebhookKey,
    WatchlistGroup,
    WatchlistItem,
)
from hmt_crypto.risk_operations import risk_health, uncertainty_status
from hmt_crypto.risk_policy import deployment_policy, policy_rejection, record_rejection

_MAX_SESSION_TOUCH_INTERVAL_SECONDS = 300

_ACCESS_COOKIE = "__Host-hmt_auth_access"
_REFRESH_COOKIE = "__Host-hmt_auth_refresh"
_CSRF_COOKIE = "__Host-hmt_auth_csrf"
_SESSION_COOKIE = "__Host-hmt_platform_session"
_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.: -]{0,127}\Z")
_LOGGER = get_logger("api.platform")


def _account_scope(account: Account) -> dict[str, object]:
    """Copy the immutable account identity into one account-owned child row."""

    return {
        "account_id": account.id,
        "region": account.region,
        "environment": account.environment,
        "mode": account.mode,
    }


def _optional_account_scope(account: Account | None) -> dict[str, object]:
    if account is None:
        return {"account_id": None, "region": None, "environment": None, "mode": None}
    return _account_scope(account)


def _payload_decimal(row: dict[str, object], key: str) -> Decimal:
    try:
        value = Decimal(str(row.get(key, "0")))
    except InvalidOperation:
        return Decimal(0)
    return value if value.is_finite() else Decimal(0)


def _payload_list(value: str | None) -> list[dict[str, object]]:
    try:
        decoded: object = json.loads(value or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(decoded, list):
        return []
    return [row for row in decoded if isinstance(row, dict)]


def _page_payload_rows(
    rows: object,
    *,
    symbol: str | None,
    status: str | None,
    order_type: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
    sort: str,
    page: int,
    page_size: int,
) -> dict[str, object]:
    if not isinstance(rows, list):
        raise HTTPException(status_code=409, detail="account_state_not_ready")
    selected = [row for row in rows if isinstance(row, dict)]
    if symbol:
        expected = symbol.upper()
        selected = [
            row
            for row in selected
            if str(row.get("product_symbol", row.get("symbol", ""))).upper() == expected
        ]
    if status:
        expected_status = status.lower()
        selected = [
            row
            for row in selected
            if str(row.get("state", row.get("status", ""))).lower() == expected_status
        ]
    if order_type:
        expected_type = order_type.lower()
        selected = [
            row for row in selected if str(row.get("order_type", "")).lower() == expected_type
        ]

    def observed_at(row: dict[str, object]) -> datetime:
        raw = row.get(
            "created_at",
            row.get("timestamp", row.get("updated_at", row.get("time", ""))),
        )
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=UTC)
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

    if date_from is not None:
        selected = [row for row in selected if observed_at(row) >= date_from]
    if date_to is not None:
        selected = [row for row in selected if observed_at(row) <= date_to]
    selected.sort(key=observed_at, reverse=sort == "newest")
    total = len(selected)
    start = (page - 1) * page_size
    return {
        "items": selected[start : start + page_size],
        "total": total,
        "page": page,
        "pageSize": page_size,
    }


def _require_entry_policy(policy: object | None, *, stage: str, reduce_only: bool) -> None:
    reason = policy_rejection(policy, stage=stage, reduce_only=reduce_only)
    if reason:
        raise HTTPException(status_code=409, detail=reason)


def _save_policy_decimal(value: str, field: str) -> Decimal:
    try:
        parsed = Decimal(value)
        if not parsed.is_finite():
            raise InvalidOperation()
        if parsed <= 0:
            reason = f"risk_policy_non_positive_{field}"
        else:
            return _positive_decimal(value)
    except (InvalidOperation, HTTPException):
        reason = f"risk_policy_malformed_{field}"
    record_rejection("save", reason)
    raise HTTPException(status_code=400, detail=reason)


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


def _json_uuid(value: object) -> object:
    """Convert the canonical JSON representation before strict UUID validation."""
    if type(value) is UUID:
        return value
    if type(value) is not str or len(value) != 36:
        return value
    try:
        return UUID(value)
    except ValueError:
        return value


JsonUUID = Annotated[UUID, BeforeValidator(_json_uuid)]


def _database_uuid(value: object) -> UUID:
    """Return an exact stdlib UUID for values loaded through asyncpg."""
    try:
        normalized = UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("invalid database UUID") from None
    if normalized.int == 0:
        raise ValueError("invalid database UUID")
    return normalized


class LoginBody(_Body):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=8, max_length=1024)


class PasswordRecoveryBody(_Body):
    access_token: str = Field(min_length=32, max_length=8192)
    new_password: str = Field(min_length=12, max_length=1024)


class PasswordChangeBody(_Body):
    new_password: str = Field(min_length=12, max_length=1024)


class InviteBody(_Body):
    email: str = Field(min_length=3, max_length=320)
    full_name: str = Field(min_length=1, max_length=128)
    role: Literal["admin", "trader", "viewer"]


class UpdateUserBody(_Body):
    role: Literal["admin", "trader", "viewer"]
    status: Literal["invited", "active", "disabled"]


class CreateAccountBody(_Body):
    profile_name: str = Field(min_length=1, max_length=128)
    environment: Literal["prod"]


class UpdateAccountBody(_Body):
    profile_name: str = Field(min_length=1, max_length=128)


class AssignmentBody(_Body):
    user_id: JsonUUID
    permission: Literal["view", "trade", "manage"]


class CredentialBody(_Body):
    api_key: str = Field(min_length=8, max_length=512)
    api_secret: str = Field(min_length=16, max_length=1024)


class WatchlistBody(_Body):
    symbol: str = Field(min_length=1, max_length=128)
    product_id: int = Field(gt=0)


class WatchlistGroupBody(_Body):
    name: str = Field(min_length=1, max_length=64)


class WatchlistGroupItemBody(WatchlistBody):
    position: int = Field(default=0, ge=0, lt=10_000)


class GttBody(_Body):
    account_id: JsonUUID
    product_id: int = Field(gt=0)
    symbol: str = Field(min_length=1, max_length=128)
    side: Literal["buy", "sell"]
    contracts: int = Field(gt=0, lt=2**63)
    trigger_kind: Literal["stop_loss", "target", "trailing_stop"]
    trigger_price: str | None = Field(default=None, max_length=64)
    trail_offset: str | None = Field(default=None, max_length=64)
    limit_price: str | None = Field(default=None, max_length=64)


class RiskPolicyBody(_Body):
    max_order_notional: str = Field(min_length=1, max_length=64)
    max_position_notional: str = Field(min_length=1, max_length=64)
    max_daily_loss: str = Field(min_length=1, max_length=64)
    max_open_orders: int = Field(ge=1, le=10_000, strict=True)
    max_inflight_signals: int = Field(default=5, ge=1, le=100, strict=True)
    usd_inr_rate: str = Field(default="100", min_length=1, max_length=64)
    allowed_product_ids: list[int] = Field(default_factory=list, max_length=500)
    product_scope_mode: Literal["SELECTED", "ALL_SUPPORTED"] = "SELECTED"
    enabled: bool
    auto_activation_enabled: Literal[False] = False


class LiveGateBody(_Body):
    entries_enabled: bool
    exits_enabled: bool
    reason: str = Field(min_length=3, max_length=256)


class GlobalEntryGateBody(_Body):
    entries_enabled: bool
    reason: str = Field(min_length=3, max_length=256)


class OrderPreviewBody(_Body):
    account_id: JsonUUID
    product_id: int = Field(gt=0)
    side: Literal["buy", "sell"]
    contracts: int = Field(gt=0, lt=2**63)
    order_type: Literal["market", "limit"]
    limit_price: str | None = Field(default=None, max_length=64)
    reduce_only: bool


class OrderIntentBody(_Body):
    preview_id: JsonUUID


class OrderActionBody(_Body):
    account_id: JsonUUID
    action: Literal["cancel", "modify"]
    order_id: int = Field(gt=0, lt=2**63)
    product_id: int = Field(gt=0, lt=2**63)
    size: int | None = Field(default=None, gt=0, lt=2**63)
    limit_price: str | None = Field(default=None, max_length=64)


class ResolveUncertainOrderBody(_Body):
    resolution: Literal["not_executed"]
    confirmation: Literal["NOT EXECUTED"]
    delta_checked: Literal[True]


class GeneralSettingsBody(_Body):
    operations_contact_email: str = Field(min_length=3, max_length=320)
    display_timezone: Literal["UTC", "Asia/Kolkata"]


class Ec2ScheduleBody(_Body):
    enabled: bool
    start_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    stop_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class Ec2StopBody(_Body):
    confirmation: Literal["STOP INSTANCE"]


class TradingViewStrategyBody(_Body):
    account_id: JsonUUID
    name: str = Field(min_length=1, max_length=128)
    product_id: int = Field(gt=0)
    symbol: str = Field(min_length=1, max_length=128)
    contracts: int = Field(gt=0, lt=2**63)
    order_type: Literal["market", "limit"]
    reduce_only: bool
    stop_loss_pct: str = Field(default="2", min_length=1, max_length=32)
    target_pct: str = Field(default="4", min_length=1, max_length=32)
    trailing_offset_pct: str = Field(default="1", min_length=1, max_length=32)
    protection_required: bool = True
    enabled: bool = False


class TradingViewStrategyStateBody(_Body):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    product_id: int | None = Field(default=None, gt=0)
    symbol: str | None = Field(default=None, min_length=1, max_length=128)
    contracts: int | None = Field(default=None, gt=0, lt=2**63)
    order_type: Literal["market", "limit"] | None = None
    reduce_only: bool | None = None
    enabled: bool | None = None
    stop_loss_pct: str | None = Field(default=None, min_length=1, max_length=32)
    target_pct: str | None = Field(default=None, min_length=1, max_length=32)
    trailing_offset_pct: str | None = Field(default=None, min_length=1, max_length=32)
    protection_required: bool | None = None


class TradingViewSignalBody(_Body):
    model_config = ConfigDict(extra="ignore", strict=True, hide_input_in_errors=True)

    webhook_key: str | None = Field(default=None, min_length=32, max_length=128)
    signal_id: str | None = Field(default=None, min_length=1, max_length=128)
    symbol: str | None = Field(default=None, min_length=1, max_length=128)
    side: Literal["buy", "sell"] | None = None
    action: Literal["buy", "sell", "exit_long", "exit_short"] | None = None
    contracts: int = Field(default=1, gt=0, lt=2**31)
    atr: str | None = Field(default=None, max_length=64)
    timestamp: int | str | None = None
    limit_price: str | None = Field(default=None, max_length=64)
    # Metadata emitted by TradingView strategies; execution remains determined by
    # the configured webhook, symbol mapping, and Delta account safety controls.
    event: Literal["SIGNAL"] | None = None
    strategy: str | None = Field(default=None, max_length=128)
    reason: str | None = Field(default=None, max_length=256)
    exchange: str | None = Field(default=None, max_length=64)
    timeframe: str | None = Field(default=None, max_length=32)
    bar_time_ms: int | None = Field(default=None, ge=0)
    alert_time_ms: int | None = Field(default=None, ge=0)
    price: str | None = Field(default=None, max_length=64)
    adx_prev: str | None = Field(default=None, max_length=64)
    adx: str | None = Field(default=None, max_length=64)
    ema21: str | None = Field(default=None, max_length=64)
    dist_ema21_atr: str | None = Field(default=None, max_length=64)
    volume: str | None = Field(default=None, max_length=64)
    vol_avg_5d: str | None = Field(default=None, max_length=64)
    di_plus: str | None = Field(default=None, max_length=64)
    di_minus: str | None = Field(default=None, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def normalize_strategy_payload(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        event = data.get("event")
        if event is not None:
            if not isinstance(event, str) or event.strip().upper() != "SIGNAL":
                raise ValueError("unsupported_tradingview_event")
            data["event"] = "SIGNAL"

        trade_type = data.pop("trade_type", None)
        if trade_type is not None:
            if not isinstance(trade_type, str):
                raise ValueError("invalid_tradingview_trade_type")
            normalized_trade_type = trade_type.strip().lower()
            if normalized_trade_type not in {"buy", "sell"}:
                raise ValueError("unsupported_tradingview_trade_type")
            if data.get("action") is not None or data.get("side") is not None:
                raise ValueError("conflicting_tradingview_direction")
            data["action"] = normalized_trade_type

        timestamp = data.get("timestamp")
        alert_time_ms = data.get("alert_time_ms")
        if timestamp is None and alert_time_ms is not None:
            if isinstance(alert_time_ms, bool) or not isinstance(alert_time_ms, int):
                raise ValueError("invalid_tradingview_alert_time")
            data["timestamp"] = alert_time_ms // 1000
        if data.get("timestamp") is None:
            raise ValueError("tradingview_timestamp_required")
        if data.get("signal_id") is None and data.get("bar_time_ms") is not None:
            identity = {
                "strategy": data.get("strategy", ""),
                "symbol": data.get("symbol", ""),
                "timeframe": data.get("timeframe", ""),
                "bar_time_ms": data.get("bar_time_ms"),
                "alert_time_ms": data.get("alert_time_ms"),
                "direction": data.get("action", data.get("side", "")),
            }
            canonical = json.dumps(
                identity, ensure_ascii=True, separators=(",", ":"), sort_keys=True
            )
            data["signal_id"] = "tv_" + hashlib.sha256(canonical.encode("ascii")).hexdigest()

        for field in (
            "atr",
            "price",
            "adx_prev",
            "adx",
            "ema21",
            "dist_ema21_atr",
            "volume",
            "vol_avg_5d",
            "di_plus",
            "di_minus",
        ):
            numeric = data.get(field)
            if isinstance(numeric, (int, float)) and not isinstance(numeric, bool):
                data[field] = str(numeric)
        return data


TradingViewWireBody = Annotated[TradingViewSignalBody | str, Body()]


def _normalize_tradingview_body(body: TradingViewSignalBody | str) -> TradingViewSignalBody:
    """Strictly parse TradingView JSON even when it is labelled text/plain."""
    if isinstance(body, TradingViewSignalBody):
        return body
    if len(body) > 4096:
        raise HTTPException(status_code=422, detail="invalid_webhook_payload")
    try:
        return TradingViewSignalBody.model_validate_json(body)
    except ValidationError as error:
        allowed = set(TradingViewSignalBody.model_fields)
        fields: set[str] = set()
        error_types: set[str] = set()
        for item in error.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        ):
            location = item.get("loc", ())
            candidate = location[-1] if location else None
            if isinstance(candidate, str) and candidate in allowed:
                fields.add(candidate)
            else:
                fields.add("unknown")
            error_types.add(str(item.get("type", "unknown"))[:64])
        _LOGGER.warning(
            "tradingview_payload_validation_failed",
            fields=sorted(fields),
            error_types=sorted(error_types),
        )
        raise HTTPException(status_code=422, detail="invalid_webhook_payload") from None


class CryptoContractSettingItem(_Body):
    product_id: int = Field(gt=0, lt=2**63)
    symbol: str = Field(min_length=1, max_length=128)
    atr_multiplier: str = Field(min_length=1, max_length=32)
    atr_period: int = Field(gt=0, le=500)
    atr_timeframe: Literal["1m", "5m", "15m", "30m", "1h", "4h", "1d"]
    stop_loss_multiplier: str = Field(min_length=1, max_length=32)
    target_multiplier: str = Field(min_length=1, max_length=32)
    lot_multiplier: int = Field(gt=0, lt=2**31)
    enabled: bool
    tradingview_symbol: str | None = Field(default=None, max_length=128)


class TradingViewConfigurationBody(_Body):
    name: str = Field(min_length=1, max_length=128)
    account_ids: list[JsonUUID] = Field(min_length=1, max_length=100)


class TradingViewConfigurationStateBody(_Body):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    account_ids: list[JsonUUID] | None = Field(default=None, min_length=1, max_length=100)
    enabled: bool | None = None


class CryptoContractSettingsBody(_Body):
    account_id: JsonUUID | None = None
    settings: list[CryptoContractSettingItem] = Field(min_length=1, max_length=500)


@dataclass(frozen=True, slots=True)
class Principal:
    profile_id: UUID
    auth_user_id: UUID
    email: str
    full_name: str
    role: str
    last_login_at: datetime | None
    password_change_required: bool


def _utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _elapsed_milliseconds(start: datetime | None, end: datetime | None) -> int | None:
    """Return a safe, non-negative elapsed duration for operator diagnostics."""
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _request_id(request: Request) -> str:
    raw = request.headers.get("idempotency-key")
    try:
        value = UUID(raw) if raw is not None else None
    except ValueError:
        value = None
    if value is None or value.int == 0:
        raise HTTPException(status_code=400, detail="idempotency_key_required")
    return str(value)


def _email(value: str) -> str:
    normalized = value.strip().casefold()
    if normalized.count("@") != 1 or any(character.isspace() for character in normalized):
        raise HTTPException(status_code=400, detail="invalid_request")
    return normalized


def _positive_decimal(value: str) -> Decimal:
    try:
        parsed = Decimal(value)
    except InvalidOperation:
        raise HTTPException(status_code=400, detail="invalid_risk_limit") from None
    exponent = parsed.as_tuple().exponent
    if not parsed.is_finite() or parsed <= 0 or type(exponent) is not int or exponent < -18:
        raise HTTPException(status_code=400, detail="invalid_risk_limit")
    return parsed


def _user_view(row: PlatformUser) -> dict[str, object]:
    return {
        "id": str(row.id),
        "email": row.email,
        "fullName": row.full_name,
        "role": row.role,
        "status": row.status,
        "createdAt": _utc(row.created_at),
        "lastLoginAt": None if row.last_login_at is None else _utc(row.last_login_at),
        "passwordChangeRequired": row.password_change_required,
    }


def _temporary_password() -> str:
    """Return a strong one-time password without retaining a recoverable copy."""
    groups = (
        "ABCDEFGHJKLMNPQRSTUVWXYZ",
        "abcdefghijkmnopqrstuvwxyz",
        "23456789",
        "!@#$%*-_=+",
    )
    characters = [secrets.choice(group) for group in groups]
    alphabet = "".join(groups)
    characters.extend(secrets.choice(alphabet) for _ in range(16))
    secrets.SystemRandom().shuffle(characters)
    return "".join(characters)


def install_platform_routes(
    app: FastAPI,
    *,
    settings: ControlApiSettings,
    database: Database,
) -> SupabaseAuthGateway:
    """Install multi-user routes and return the owned Auth gateway for shutdown."""

    if not settings.multi_user_enabled:
        raise ValueError("multi-user routes require enabled settings")
    assert settings.supabase_url is not None
    assert settings.supabase_publishable_key is not None
    assert settings.supabase_secret_key is not None
    assert settings.aws_region is not None
    auth = SupabaseAuthGateway(
        base_url=settings.supabase_url,
        publishable_key=settings.supabase_publishable_key.get_secret_value(),
        secret_key=settings.supabase_secret_key.get_secret_value(),
    )
    secret_store = AwsDeltaSecretStore(
        region=settings.aws_region,
        prefix=settings.delta_secret_prefix,
    )
    infrastructure = AwsEc2Control(region=settings.aws_region)

    def require_origin(request: Request) -> None:
        if request.headers.get("origin") != settings.allowed_origin:
            raise HTTPException(status_code=403, detail="origin_rejected")

    def require_csrf(request: Request) -> None:
        require_origin(request)
        cookie = request.cookies.get(_CSRF_COOKIE)
        header = request.headers.get("x-csrf-token")
        if cookie is None or header is None or not hmac.compare_digest(cookie, header):
            raise HTTPException(status_code=403, detail="csrf_rejected")

    def require_manual_trading_allowed() -> None:
        if settings.tradingview_only:
            raise HTTPException(status_code=409, detail="manual_trading_disabled")

    def require_trading_writes_allowed() -> None:
        if settings.private_read_only:
            raise HTTPException(status_code=409, detail="private_read_only")

    async def principal(
        request: Request, *, mutation: bool = False, password_change_route: bool = False
    ) -> Principal:
        if mutation:
            require_csrf(request)
        access = request.cookies.get(_ACCESS_COOKIE)
        platform_token = request.cookies.get(_SESSION_COOKIE)
        if access is None or platform_token is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        try:
            identity = await auth.user(access)
        except AuthenticationRejected:
            raise HTTPException(status_code=401, detail="authentication_required") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        now = datetime.now(UTC)
        token_sha256 = hashlib.sha256(platform_token.encode("utf-8")).hexdigest()
        async with database.transaction() as session:
            result = (
                await session.execute(
                    select(PlatformUser, PlatformSession)
                    .join(PlatformSession, PlatformSession.user_id == PlatformUser.id)
                    .where(
                        PlatformUser.auth_user_id == identity.auth_user_id,
                        PlatformSession.token_sha256 == token_sha256,
                    )
                )
            ).one_or_none()
            if result is None:
                raise HTTPException(status_code=401, detail="authentication_required")
            row, platform_session = result
            if (
                row.status != "active"
                or row.email.casefold() != identity.email
                or platform_session.revoked_at is not None
                or platform_session.expires_at <= now
                or platform_session.last_seen_at
                <= now - timedelta(seconds=settings.session_idle_seconds)
            ):
                raise HTTPException(status_code=403, detail="account_disabled_or_unassigned")
            if row.password_change_required and not password_change_route:
                raise HTTPException(status_code=403, detail="password_change_required")
            touch_interval = timedelta(
                seconds=min(
                    _MAX_SESSION_TOUCH_INTERVAL_SECONDS,
                    max(30, settings.session_idle_seconds // 2),
                )
            )
            if platform_session.last_seen_at <= now - touch_interval:
                platform_session.last_seen_at = now
                platform_session.expires_at = now + timedelta(
                    seconds=settings.session_absolute_seconds
                )
            return Principal(
                row.id,
                row.auth_user_id,
                row.email,
                row.full_name,
                row.role,
                row.last_login_at,
                row.password_change_required,
            )

    async def admin(request: Request, *, mutation: bool = False) -> Principal:
        actor = await principal(request, mutation=mutation)
        if actor.role != "admin":
            raise HTTPException(status_code=403, detail="admin_required")
        if mutation and (
            actor.last_login_at is None
            or actor.last_login_at < datetime.now(UTC) - timedelta(minutes=15)
        ):
            raise HTTPException(status_code=401, detail="fresh_authentication_required")
        return actor

    async def qualification_status(
        session: object,
        *,
        account_id: UUID,
        now: datetime,
    ) -> tuple[bool, str, LiveQualificationEvidence | None, list[PrivateStreamEvidence]]:
        account = await session.get(Account, account_id)  # type: ignore[attr-defined]
        lease = await session.scalar(  # type: ignore[attr-defined]
            select(PrivateWorkerLease).where(
                PrivateWorkerLease.account_id == account_id,
                PrivateWorkerLease.lease_until > now,
            )
        )
        evidence = await session.scalar(  # type: ignore[attr-defined]
            select(LiveQualificationEvidence)
            .where(LiveQualificationEvidence.account_id == account_id)
            .order_by(desc(LiveQualificationEvidence.created_at))
            .limit(1)
        )
        streams = list(
            await session.scalars(  # type: ignore[attr-defined]
                select(PrivateStreamEvidence).where(
                    PrivateStreamEvidence.account_id == account_id,
                    PrivateStreamEvidence.observed_at >= now - timedelta(seconds=45),
                    PrivateStreamEvidence.state.in_(("snapshot", "live")),
                )
            )
        )
        required_channels = {"orders", "positions", "margins", "v2/user_trades"}
        if account is None or lease is None:
            return False, "worker_lease_missing", evidence, streams
        if {row.channel for row in streams} != required_channels or any(
            row.credential_version != lease.credential_version
            or row.worker_owner_id != lease.owner_id
            or row.worker_generation != lease.generation
            for row in streams
        ):
            return False, "private_stream_stale", evidence, streams
        if evidence is None or evidence.status != "qualified":
            return False, "qualification_missing", evidence, streams
        binding = json.dumps(
            {
                "accountId": str(account.id),
                "credentialVersion": lease.credential_version,
                "environment": account.environment,
                "region": account.region,
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        expected = hashlib.sha256(binding.encode("utf-8")).hexdigest()
        if evidence.evidence_sha256 != expected:
            return False, "qualification_binding_changed", evidence, streams
        return True, "qualified", evidence, streams

    async def live_gate_prerequisite(
        session: object,
        *,
        account_id: UUID,
        now: datetime,
        for_entry: bool,
    ) -> str | None:
        account = await session.get(Account, account_id)  # type: ignore[attr-defined]
        control = await session.scalar(  # type: ignore[attr-defined]
            select(AccountLiveControl).where(AccountLiveControl.account_id == account_id)
        )
        lease = await session.scalar(  # type: ignore[attr-defined]
            select(PrivateWorkerLease).where(
                PrivateWorkerLease.account_id == account_id,
                PrivateWorkerLease.lease_until > now,
            )
        )
        snapshot = await session.scalar(  # type: ignore[attr-defined]
            select(PrivateReconciliationSnapshot)
            .where(PrivateReconciliationSnapshot.account_id == account_id)
            .order_by(desc(PrivateReconciliationSnapshot.observed_at))
            .limit(1)
        )
        if account is None or control is None:
            return "account_not_found"
        if account.mode != "LIVE" or account.environment != "prod":
            return "account_not_live"
        if account.identity_verified_at is None or control.credential_state != "verified":
            return "credential_not_verified"
        if lease is None:
            return "worker_lease_missing"
        if (
            control.reconciliation_state != "ready"
            or control.reconciled_at is None
            or control.reconciled_at < now - timedelta(seconds=60)
            or snapshot is None
            or snapshot.outcome != "ready"
            or not snapshot.complete
            or snapshot.worker_owner_id != lease.owner_id
            or snapshot.worker_generation != lease.generation
            or snapshot.credential_version != lease.credential_version
        ):
            return "reconciliation_stale"
        qualification_ready, qualification_reason, _, _ = await qualification_status(
            session, account_id=account_id, now=now
        )
        if not qualification_ready:
            return qualification_reason if for_entry else None
        if not for_entry:
            return None
        uncertain_submissions = int(
            await session.scalar(  # type: ignore[attr-defined]
                select(func.count(LiveOrderSubmission.id)).where(
                    LiveOrderSubmission.account_id == account_id,
                    LiveOrderSubmission.status == "UNCERTAIN",
                )
            )
            or 0
        )
        uncertain_actions = int(
            await session.scalar(  # type: ignore[attr-defined]
                select(func.count(LiveOrderAction.id)).where(
                    LiveOrderAction.account_id == account_id,
                    LiveOrderAction.status == "UNCERTAIN",
                )
            )
            or 0
        )
        if uncertain_submissions or uncertain_actions:
            return "uncertain_operations_unresolved"
        risk = await session.scalar(  # type: ignore[attr-defined]
            select(AccountRiskPolicy).where(AccountRiskPolicy.account_id == account_id)
        )
        if risk is None:
            return "risk_policy_missing"
        try:
            product_ids = tuple(int(value) for value in json.loads(risk.allowed_product_ids))
        except (TypeError, ValueError):
            return "risk_product_scope_invalid"
        if not product_ids:
            return "risk_product_scope_empty"
        fresh_quotes = int(
            await session.scalar(  # type: ignore[attr-defined]
                select(func.count(MarketQuote.id)).where(
                    MarketQuote.region == account.region,
                    MarketQuote.environment == account.environment,
                    MarketQuote.product_id.in_(product_ids),
                    MarketQuote.observed_at >= now - timedelta(seconds=30),
                )
            )
            or 0
        )
        return None if fresh_quotes == len(set(product_ids)) else "quote_stale"

    async def append_audit(
        session: object,
        *,
        actor: Principal | None,
        action: str,
        target_type: str,
        target_id: str,
        outcome: str,
        request_id: str,
        details: dict[str, object] | None = None,
    ) -> None:
        session.add(  # type: ignore[attr-defined]
            PlatformAuditEvent(
                id=uuid4(),
                actor_user_id=None if actor is None else actor.profile_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                outcome=outcome,
                request_id=request_id,
                details=json.dumps(details or {}, separators=(",", ":"), sort_keys=True),
                occurred_at=datetime.now(UTC),
            )
        )

    async def account_permission(session: object, actor: Principal, account_id: UUID) -> str:
        active = await session.scalar(  # type: ignore[attr-defined]
            select(Account.id).where(Account.id == account_id, Account.archived_at.is_(None))
        )
        if active is None:
            raise HTTPException(status_code=404, detail="account_not_found")
        if actor.role == "admin":
            return "manage"
        permission = await session.scalar(  # type: ignore[attr-defined]
            select(AccountAssignment.permission).where(
                AccountAssignment.user_id == actor.profile_id,
                AccountAssignment.account_id == account_id,
            )
        )
        if permission is None:
            raise HTTPException(status_code=404, detail="account_not_found")
        return str(permission)

    def set_auth_cookies(
        response: JSONResponse,
        access: str,
        refresh: str,
        csrf: str,
        platform_token: str,
        age: int,
    ) -> None:
        persistent_age = 315_360_000  # Ten years; server-side revocation remains authoritative.
        for name, value, httponly in (
            (_ACCESS_COOKIE, access, True),
            (_REFRESH_COOKIE, refresh, True),
            (_CSRF_COOKIE, csrf, False),
            (_SESSION_COOKIE, platform_token, True),
        ):
            response.set_cookie(
                name,
                value,
                httponly=httponly,
                secure=True,
                samesite="strict",
                path="/",
                max_age=(age if name == _ACCESS_COOKIE else persistent_age),
            )

    def clear_auth_cookies(response: JSONResponse) -> None:
        for name in (_ACCESS_COOKIE, _REFRESH_COOKIE, _CSRF_COOKIE, _SESSION_COOKIE):
            response.delete_cookie(name, path="/", secure=True, samesite="strict")

    @app.post("/api/v1/auth/password")
    async def complete_password_recovery(
        body: PasswordRecoveryBody, request: Request
    ) -> dict[str, object]:
        require_origin(request)
        try:
            identity = await auth.update_password(body.access_token, body.new_password)
        except AuthenticationRejected:
            raise HTTPException(status_code=401, detail="password_recovery_rejected") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        async with database.transaction() as session:
            row = await session.scalar(
                select(PlatformUser).where(PlatformUser.auth_user_id == identity.auth_user_id)
            )
            if row is None or row.status == "disabled":
                raise HTTPException(status_code=403, detail="account_disabled_or_unassigned")
            sessions = (
                await session.execute(
                    select(PlatformSession).where(
                        PlatformSession.user_id == row.id,
                        PlatformSession.revoked_at.is_(None),
                    )
                )
            ).scalars()
            now = datetime.now(UTC)
            # A successful out-of-band recovery also proves possession of the
            # Supabase recovery token and satisfies the forced-change control.
            row.password_change_required = False
            row.updated_at = now
            for platform_session in sessions:
                platform_session.revoked_at = now
            await append_audit(
                session,
                actor=Principal(
                    row.id,
                    row.auth_user_id,
                    row.email,
                    row.full_name,
                    row.role,
                    row.last_login_at,
                    row.password_change_required,
                ),
                action="USER_PASSWORD_RECOVERED",
                target_type="user",
                target_id=str(row.id),
                outcome="SUCCEEDED",
                request_id=str(uuid4()),
            )
        return {"updated": True}

    @app.post("/api/v1/auth/change-password")
    async def change_temporary_password(
        body: PasswordChangeBody, request: Request
    ) -> dict[str, object]:
        """Replace a temporary password and release only this authenticated user."""
        actor = await principal(request, mutation=True, password_change_route=True)
        if not actor.password_change_required:
            raise HTTPException(status_code=409, detail="password_change_not_required")
        access = request.cookies.get(_ACCESS_COOKIE)
        if access is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        try:
            identity = await auth.update_password(access, body.new_password)
        except AuthenticationRejected:
            raise HTTPException(status_code=401, detail="password_change_rejected") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        if identity.auth_user_id != actor.auth_user_id:
            raise HTTPException(status_code=403, detail="identity_mismatch")
        async with database.transaction() as session:
            row = await session.get(PlatformUser, actor.profile_id, with_for_update=True)
            if row is None or row.status != "active" or not row.password_change_required:
                raise HTTPException(status_code=409, detail="password_change_not_required")
            row.password_change_required = False
            row.updated_at = datetime.now(UTC)
            await append_audit(
                session,
                actor=actor,
                action="USER_TEMPORARY_PASSWORD_CHANGED",
                target_type="user",
                target_id=str(row.id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
            )
        return {"updated": True}

    @app.post("/api/v1/auth/login")
    async def platform_login(body: LoginBody, request: Request) -> JSONResponse:
        require_origin(request)
        try:
            tokens = await auth.login(_email(body.email), body.password)
        except AuthenticationRejected:
            raise HTTPException(status_code=401, detail="authentication_failed") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        now = datetime.now(UTC)
        platform_token = secrets.token_urlsafe(32)
        platform_token_sha256 = hashlib.sha256(platform_token.encode("utf-8")).hexdigest()
        async with database.transaction() as session:
            row = (
                await session.execute(
                    select(PlatformUser).where(
                        PlatformUser.auth_user_id == tokens.identity.auth_user_id
                    )
                )
            ).scalar_one_or_none()
            if (
                row is None
                or row.status == "disabled"
                or row.email.casefold() != tokens.identity.email
            ):
                raise HTTPException(status_code=403, detail="account_disabled_or_unassigned")
            row.status = "active"
            row.last_login_at = now
            row.updated_at = now
            actor = Principal(
                row.id,
                row.auth_user_id,
                row.email,
                row.full_name,
                row.role,
                now,
                row.password_change_required,
            )
            active_sessions = list(
                (
                    await session.execute(
                        select(PlatformSession)
                        .where(
                            PlatformSession.user_id == row.id,
                            PlatformSession.revoked_at.is_(None),
                            PlatformSession.expires_at > now,
                        )
                        .order_by(PlatformSession.created_at)
                    )
                ).scalars()
            )
            overflow = max(0, len(active_sessions) - settings.max_sessions + 1)
            for old_session in active_sessions[:overflow]:
                old_session.revoked_at = now
            session.add(
                PlatformSession(
                    id=uuid4(),
                    user_id=row.id,
                    token_sha256=platform_token_sha256,
                    created_at=now,
                    expires_at=now + timedelta(seconds=settings.session_absolute_seconds),
                    last_seen_at=now,
                    revoked_at=None,
                    user_agent_sha256=hashlib.sha256(
                        request.headers.get("user-agent", "").encode("utf-8")
                    ).hexdigest(),
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="AUTH_LOGIN",
                target_type="user",
                target_id=str(row.id),
                outcome="SUCCEEDED",
                request_id=str(uuid4()),
            )
        csrf = secrets.token_urlsafe(32)
        response = JSONResponse(
            {
                "authenticated": True,
                "csrfToken": csrf,
                "readOnlyMode": settings.private_read_only,
                "user": {
                    "id": str(actor.profile_id),
                    "email": actor.email,
                    "fullName": actor.full_name,
                    "role": actor.role,
                    "passwordChangeRequired": actor.password_change_required,
                },
            }
        )
        set_auth_cookies(
            response,
            tokens.access_token,
            tokens.refresh_token,
            csrf,
            platform_token,
            tokens.expires_in,
        )
        return response

    @app.get("/api/v1/auth/session")
    async def platform_session(request: Request) -> JSONResponse:
        try:
            actor = await principal(request, password_change_route=True)
        except HTTPException as error:
            if error.status_code not in {401, 403}:
                raise
            response = JSONResponse(
                {
                    "authenticated": False,
                    "csrfToken": None,
                    "readOnlyMode": settings.private_read_only,
                    "user": None,
                }
            )
            clear_auth_cookies(response)
            return response
        return JSONResponse(
            {
                "authenticated": True,
                "csrfToken": request.cookies.get(_CSRF_COOKIE),
                "readOnlyMode": settings.private_read_only,
                "user": {
                    "id": str(actor.profile_id),
                    "email": actor.email,
                    "fullName": actor.full_name,
                    "role": actor.role,
                    "passwordChangeRequired": actor.password_change_required,
                },
            }
        )

    @app.post("/api/v1/auth/refresh")
    async def refresh_platform_session(request: Request) -> JSONResponse:
        """Rotate Supabase tokens and keep an active application session alive."""

        require_origin(request)
        refresh = request.cookies.get(_REFRESH_COOKIE)
        platform_token = request.cookies.get(_SESSION_COOKIE)
        csrf = request.cookies.get(_CSRF_COOKIE)
        if refresh is None or platform_token is None or csrf is None:
            raise HTTPException(status_code=401, detail="authentication_required")
        try:
            tokens = await auth.refresh(refresh)
        except AuthenticationRejected:
            raise HTTPException(status_code=401, detail="authentication_required") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        now = datetime.now(UTC)
        token_sha256 = hashlib.sha256(platform_token.encode("utf-8")).hexdigest()
        async with database.transaction() as session:
            result = (
                await session.execute(
                    select(PlatformUser, PlatformSession)
                    .join(PlatformSession, PlatformSession.user_id == PlatformUser.id)
                    .where(
                        PlatformUser.auth_user_id == tokens.identity.auth_user_id,
                        PlatformSession.token_sha256 == token_sha256,
                    )
                )
            ).one_or_none()
            if result is None:
                raise HTTPException(status_code=401, detail="authentication_required")
            row, platform_session = result
            if (
                row.status != "active"
                or row.email.casefold() != tokens.identity.email
                or platform_session.revoked_at is not None
            ):
                raise HTTPException(status_code=403, detail="account_disabled_or_unassigned")
            touch_interval = timedelta(
                seconds=min(
                    _MAX_SESSION_TOUCH_INTERVAL_SECONDS,
                    max(30, settings.session_idle_seconds // 2),
                )
            )
            if platform_session.last_seen_at <= now - touch_interval:
                platform_session.last_seen_at = now
                platform_session.expires_at = now + timedelta(
                    seconds=settings.session_absolute_seconds
                )
            actor = Principal(
                row.id,
                row.auth_user_id,
                row.email,
                row.full_name,
                row.role,
                row.last_login_at,
                row.password_change_required,
            )
        response = JSONResponse(
            {
                "authenticated": True,
                "csrfToken": csrf,
                "readOnlyMode": settings.private_read_only,
                "user": {
                    "id": str(actor.profile_id),
                    "email": actor.email,
                    "fullName": actor.full_name,
                    "role": actor.role,
                    "passwordChangeRequired": actor.password_change_required,
                },
            }
        )
        set_auth_cookies(
            response,
            tokens.access_token,
            tokens.refresh_token,
            csrf,
            platform_token,
            tokens.expires_in,
        )
        return response

    @app.delete("/api/v1/auth/session")
    async def platform_logout(request: Request) -> JSONResponse:
        actor = await principal(request, mutation=True, password_change_route=True)
        access = request.cookies.get(_ACCESS_COOKIE)
        platform_token = request.cookies.get(_SESSION_COOKIE)
        if access is not None:
            await auth.logout(access)
        async with database.transaction() as session:
            if platform_token is not None:
                token_sha256 = hashlib.sha256(platform_token.encode("utf-8")).hexdigest()
                platform_session = await session.scalar(
                    select(PlatformSession).where(
                        PlatformSession.user_id == actor.profile_id,
                        PlatformSession.token_sha256 == token_sha256,
                    )
                )
                if platform_session is not None and platform_session.revoked_at is None:
                    platform_session.revoked_at = datetime.now(UTC)
            await append_audit(
                session,
                actor=actor,
                action="AUTH_LOGOUT",
                target_type="user",
                target_id=str(actor.profile_id),
                outcome="SUCCEEDED",
                request_id=str(uuid4()),
            )
        response = JSONResponse({"authenticated": False})
        clear_auth_cookies(response)
        return response

    @app.get("/api/v1/admin/users")
    async def list_users(request: Request) -> dict[str, object]:
        await admin(request)
        async with database.transaction() as session:
            rows = (
                await session.execute(select(PlatformUser).order_by(PlatformUser.email))
            ).scalars()
            return {"users": [_user_view(row) for row in rows]}

    @app.post("/api/v1/admin/users")
    async def create_user(body: InviteBody, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        email = _email(body.email)
        full_name = body.full_name.strip()
        temporary_password = _temporary_password()
        async with database.transaction() as session:
            existing = await session.scalar(
                select(PlatformUser.id).where(PlatformUser.email == email)
            )
            if existing is not None:
                raise HTTPException(status_code=409, detail="user_already_exists")
        try:
            identity = await auth.create_user(email, temporary_password)
        except AuthenticationRejected:
            raise HTTPException(status_code=409, detail="user_creation_rejected") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        now = datetime.now(UTC)
        try:
            async with database.transaction() as session:
                row = PlatformUser(
                    id=uuid4(),
                    auth_user_id=identity.auth_user_id,
                    email=email,
                    full_name=full_name,
                    role=body.role,
                    status="active",
                    password_change_required=True,
                    created_at=now,
                    updated_at=now,
                    last_login_at=None,
                )
                session.add(row)
                await session.flush()
                await append_audit(
                    session,
                    actor=actor,
                    action="USER_CREATED_WITH_TEMPORARY_PASSWORD",
                    target_type="user",
                    target_id=str(row.id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"role": body.role},
                )
                result = _user_view(row)
        except (IntegrityError, PersistenceError):
            try:
                await auth.delete_user(identity.auth_user_id)
            except AuthenticationUnavailable:
                _LOGGER.error(
                    "orphaned_auth_user_cleanup_failed",
                    request_id=request_id,
                    auth_user_id=str(identity.auth_user_id),
                )
            raise HTTPException(status_code=409, detail="user_creation_failed") from None
        return {"user": result, "temporaryPassword": temporary_password}

    @app.post("/api/v1/admin/users/invite")
    async def invite_user(body: InviteBody, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        email = _email(body.email)
        try:
            identity = await auth.invite(email, redirect_to=settings.allowed_origin)
        except AuthenticationRejected:
            raise HTTPException(status_code=409, detail="invite_rejected") from None
        now = datetime.now(UTC)
        try:
            async with database.transaction() as session:
                row = PlatformUser(
                    id=uuid4(),
                    auth_user_id=identity.auth_user_id,
                    email=email,
                    full_name=body.full_name.strip(),
                    role=body.role,
                    status="invited",
                    password_change_required=False,
                    created_at=now,
                    updated_at=now,
                    last_login_at=None,
                )
                session.add(row)
                await session.flush()
                await append_audit(
                    session,
                    actor=actor,
                    action="USER_INVITED",
                    target_type="user",
                    target_id=str(row.id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"role": body.role},
                )
                result = _user_view(row)
        except IntegrityError:
            raise HTTPException(status_code=409, detail="user_already_exists") from None
        return result

    @app.post("/api/v1/admin/users/{user_id}/temporary-password")
    async def issue_temporary_password(user_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if user_id == actor.profile_id:
            raise HTTPException(status_code=409, detail="cannot_reset_own_password")
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id)
            if row is None or row.status == "disabled":
                raise HTTPException(status_code=404, detail="user_not_found")
            auth_user_id = row.auth_user_id
        temporary_password = _temporary_password()
        try:
            await auth.update_user_password(auth_user_id, temporary_password)
        except AuthenticationRejected:
            raise HTTPException(status_code=409, detail="password_update_rejected") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id, with_for_update=True)
            if row is None or row.status == "disabled":
                raise HTTPException(status_code=404, detail="user_not_found")
            row.password_change_required = True
            row.updated_at = now
            sessions = list(
                await session.scalars(
                    select(PlatformSession).where(
                        PlatformSession.user_id == user_id,
                        PlatformSession.revoked_at.is_(None),
                    )
                )
            )
            for platform_session in sessions:
                platform_session.revoked_at = now
            await append_audit(
                session,
                actor=actor,
                action="USER_TEMPORARY_PASSWORD_ISSUED",
                target_type="user",
                target_id=str(user_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"sessionCount": len(sessions)},
            )
        return {"temporaryPassword": temporary_password}

    @app.patch("/api/v1/admin/users/{user_id}")
    async def update_user(
        user_id: UUID, body: UpdateUserBody, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if user_id == actor.profile_id and (body.status == "disabled" or body.role != "admin"):
            raise HTTPException(status_code=409, detail="cannot_remove_own_admin_access")
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="user_not_found")
            row.role, row.status, row.updated_at = body.role, body.status, datetime.now(UTC)
            if body.status == "disabled":
                now = datetime.now(UTC)
                sessions = (
                    await session.execute(
                        select(PlatformSession).where(
                            PlatformSession.user_id == row.id,
                            PlatformSession.revoked_at.is_(None),
                        )
                    )
                ).scalars()
                for platform_session in sessions:
                    platform_session.revoked_at = now
            await append_audit(
                session,
                actor=actor,
                action="USER_UPDATED",
                target_type="user",
                target_id=str(row.id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"role": body.role, "status": body.status},
            )
            return _user_view(row)

    @app.post("/api/v1/admin/users/{user_id}/revoke-sessions")
    async def revoke_user_sessions(user_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="user_not_found")
            sessions = list(
                (
                    await session.execute(
                        select(PlatformSession).where(
                            PlatformSession.user_id == user_id,
                            PlatformSession.revoked_at.is_(None),
                        )
                    )
                ).scalars()
            )
            for platform_session in sessions:
                platform_session.revoked_at = now
            await append_audit(
                session,
                actor=actor,
                action="USER_SESSIONS_REVOKED",
                target_type="user",
                target_id=str(user_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"sessionCount": len(sessions)},
            )
        return {"revoked": len(sessions)}

    @app.delete("/api/v1/admin/users/{user_id}")
    async def delete_user(user_id: UUID, request: Request) -> dict[str, object]:
        """Deprovision a user while retaining its disabled audit identity."""
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if user_id == actor.profile_id:
            raise HTTPException(status_code=409, detail="cannot_delete_current_user")
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id, with_for_update=True)
            if row is None:
                raise HTTPException(status_code=404, detail="user_not_found")
            auth_user_id = row.auth_user_id
            sessions = list(
                await session.scalars(
                    select(PlatformSession).where(
                        PlatformSession.user_id == user_id,
                        PlatformSession.revoked_at.is_(None),
                    )
                )
            )
            for platform_session in sessions:
                platform_session.revoked_at = now
            assignment_ids = list(
                await session.scalars(
                    select(AccountAssignment.id).where(AccountAssignment.user_id == user_id)
                )
            )
            await session.execute(
                sql_delete(AccountAssignment).where(AccountAssignment.user_id == user_id)
            )
            assignment_count = len(assignment_ids)
            row.status = "disabled"
            row.password_change_required = False
            row.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="USER_DEPROVISIONED",
                target_type="user",
                target_id=str(user_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={
                    "sessionCount": len(sessions),
                    "assignmentCount": assignment_count,
                },
            )
        try:
            await auth.delete_user(auth_user_id)
        except AuthenticationUnavailable:
            # The local identity is already disabled, so access remains fail-closed.
            raise HTTPException(status_code=503, detail="auth_user_deletion_pending") from None
        return {
            "deleted": True,
            "userId": str(user_id),
            "revoked": len(sessions),
            "assignmentsRemoved": assignment_count,
        }

    @app.post("/api/v1/admin/users/{user_id}/password-reset")
    async def send_user_password_reset(user_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        async with database.transaction() as session:
            row = await session.get(PlatformUser, user_id)
            if row is None:
                raise HTTPException(status_code=404, detail="user_not_found")
            email = row.email
        try:
            await auth.send_password_reset(email, redirect_to=settings.allowed_origin)
        except AuthenticationRejected:
            raise HTTPException(status_code=409, detail="password_reset_rejected") from None
        except AuthenticationUnavailable:
            raise HTTPException(status_code=503, detail="authentication_unavailable") from None
        async with database.transaction() as session:
            await append_audit(
                session,
                actor=actor,
                action="USER_PASSWORD_RESET_SENT",
                target_type="user",
                target_id=str(user_id),
                outcome="SUCCEEDED",
                request_id=request_id,
            )
        return {"sent": True}

    @app.get("/api/v1/accounts")
    async def list_accounts(request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            if actor.role == "admin":
                query = (
                    select(
                        Account,
                        literal("manage").label("permission"),
                        AccountLiveControl,
                    )
                    .outerjoin(AccountLiveControl, AccountLiveControl.account_id == Account.id)
                    .where(
                        Account.region == "india",
                        Account.environment == "prod",
                        Account.mode == "LIVE",
                        Account.archived_at.is_(None),
                    )
                )
            else:
                query = (
                    select(Account, AccountAssignment.permission, AccountLiveControl)
                    .join(AccountAssignment, AccountAssignment.account_id == Account.id)
                    .outerjoin(AccountLiveControl, AccountLiveControl.account_id == Account.id)
                    .where(
                        AccountAssignment.user_id == actor.profile_id,
                        Account.region == "india",
                        Account.environment == "prod",
                        Account.mode == "LIVE",
                        Account.archived_at.is_(None),
                    )
                )
            rows = (await session.execute(query.order_by(Account.profile_name))).all()
            now = datetime.now(UTC)
            payload: list[dict[str, object]] = []
            for account, permission, control in rows:
                lease = await session.scalar(
                    select(PrivateWorkerLease).where(PrivateWorkerLease.account_id == account.id)
                )
                snapshot = await session.scalar(
                    select(PrivateReconciliationSnapshot)
                    .where(PrivateReconciliationSnapshot.account_id == account.id)
                    .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                    .limit(1)
                )
                protection_count = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(GttOrder)
                        .where(
                            GttOrder.account_id == account.id,
                            GttOrder.status.in_(("armed", "triggered")),
                        )
                    )
                    or 0
                )
                observed = None if snapshot is None else snapshot.observed_at
                reconciled = None if control is None else control.reconciled_at
                payload.append(
                    {
                        "id": str(account.id),
                        "profileName": account.profile_name,
                        "region": account.region,
                        "environment": account.environment,
                        "mode": account.mode,
                        "permission": permission,
                        "identityVerified": account.identity_verified_at is not None,
                        "credentialConfigured": account.current_credential_version is not None,
                        "credentialState": (
                            "unconfigured" if control is None else control.credential_state
                        ),
                        "credentialVersion": account.current_credential_version,
                        "reconciliationState": (
                            "unknown" if control is None else control.reconciliation_state
                        ),
                        "reconciledAt": (
                            None
                            if control is None or control.reconciled_at is None
                            else _utc(control.reconciled_at)
                        ),
                        "leaseActive": bool(lease is not None and lease.lease_until > now),
                        "leaseUntil": None if lease is None else _utc(lease.lease_until),
                        "fresh": bool(
                            reconciled is not None
                            and reconciled >= now - timedelta(seconds=60)
                            and control is not None
                            and control.reconciliation_state == "ready"
                        ),
                        "observedAt": None if observed is None else _utc(observed),
                        "activeProtectionCount": protection_count,
                        "entriesEnabled": False if control is None else control.entries_enabled,
                        "exitsEnabled": False if control is None else control.exits_enabled,
                    }
                )
            return {"accounts": payload}

    @app.post("/api/v1/accounts")
    async def create_account(body: CreateAccountBody, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        profile_name = " ".join(body.profile_name.strip().split())
        if _PROFILE.fullmatch(profile_name) is None:
            raise HTTPException(status_code=400, detail="invalid_profile_name")
        now, account_id = datetime.now(UTC), uuid4()
        stage = "owner_lookup"
        try:
            async with database.transaction() as session:
                owner = await session.get(PlatformUser, actor.profile_id)
                if owner is None or owner.status == "disabled":
                    raise HTTPException(status_code=404, detail="owner_not_found")
                existing = await session.scalar(
                    select(Account.id).where(
                        Account.region == "india",
                        Account.environment == body.environment,
                        Account.mode == "LIVE",
                        Account.profile_name == profile_name,
                    )
                )
                if existing is not None:
                    raise HTTPException(status_code=409, detail="account_name_exists")
                account = Account(
                    id=account_id,
                    region="india",
                    environment=body.environment,
                    mode="LIVE",
                    profile_name=profile_name,
                    external_user_id=None,
                    external_account_id=None,
                    identity_verified_at=None,
                    current_credential_version=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(account)
                # Materialize the account parent before inserting assignment and
                # readiness rows.  The Account mapper also participates in the
                # credential-version FK cycle, so relying on implicit unit-of-work
                # ordering can send its dependants first on PostgreSQL.
                stage = "account_parent"
                await session.flush()
                session.add(
                    AccountAssignment(
                        id=uuid4(),
                        user_id=owner.id,
                        **_account_scope(account),
                        permission="manage",
                        created_at=now,
                        updated_at=now,
                    )
                )
                session.add(
                    AccountLiveControl(
                        id=uuid4(),
                        **_account_scope(account),
                        credential_state="unconfigured",
                        reconciliation_state="unknown",
                        entries_enabled=False,
                        exits_enabled=False,
                        verified_at=None,
                        reconciled_at=None,
                        last_error_code=None,
                        version=1,
                        created_at=now,
                        updated_at=now,
                    )
                )
                # Keep the audit record after all account-owned FK rows.  This
                # makes a failed child write roll back the whole operation while
                # preserving deterministic insertion order.
                stage = "account_children"
                await session.flush()
                stage = "account_audit"
                await append_audit(
                    session,
                    actor=actor,
                    action="ACCOUNT_CREATED",
                    target_type="account",
                    target_id=str(account.id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"environment": body.environment, "mode": "LIVE"},
                )
        except IntegrityError:
            raise HTTPException(status_code=409, detail="account_name_exists") from None
        except PersistenceError:
            _LOGGER.error(
                "account_create_failed",
                request_id=request_id,
                operation="account_create",
                stage=stage,
                error_code="account_create_failed",
            )
            raise HTTPException(status_code=503, detail="account_create_failed") from None
        return {"id": str(account_id), "status": "credential_required", "mode": "LIVE"}

    @app.patch("/api/v1/accounts/{account_id}")
    async def update_account(
        account_id: UUID, body: UpdateAccountBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        now = datetime.now(UTC)
        profile_name = " ".join(body.profile_name.strip().split())
        if _PROFILE.fullmatch(profile_name) is None:
            raise HTTPException(status_code=400, detail="invalid_profile_name")
        try:
            async with database.transaction() as session:
                account = await session.get(Account, account_id, with_for_update=True)
                if account is None or account.archived_at is not None:
                    raise HTTPException(status_code=404, detail="account_not_found")
                permission = await account_permission(session, actor, account_id)
                if actor.role != "admin" and permission != "manage":
                    raise HTTPException(status_code=403, detail="manage_permission_required")
                account.profile_name = profile_name
                account.updated_at = now
                await append_audit(
                    session,
                    actor=actor,
                    action="ACCOUNT_RENAMED",
                    target_type="account",
                    target_id=str(account.id),
                    outcome="SUCCEEDED",
                    request_id=_request_id(request),
                    details={"profileName": profile_name},
                )
        except IntegrityError:
            raise HTTPException(status_code=409, detail="account_name_exists") from None
        return {"id": str(account_id), "profileName": profile_name}

    @app.delete("/api/v1/accounts/{account_id}")
    async def archive_account(account_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        now = datetime.now(UTC)
        if actor.last_login_at is None or now - actor.last_login_at > timedelta(minutes=15):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        async with database.transaction() as session:
            account = await session.get(Account, account_id, with_for_update=True)
            if account is None or account.archived_at is not None:
                raise HTTPException(status_code=404, detail="account_not_found")
            control = await session.scalar(
                select(AccountLiveControl)
                .where(AccountLiveControl.account_id == account_id)
                .with_for_update()
            )
            lease = await session.scalar(
                select(PrivateWorkerLease)
                .where(PrivateWorkerLease.account_id == account_id)
                .with_for_update()
            )
            if control is None or control.entries_enabled or control.exits_enabled:
                raise HTTPException(status_code=409, detail="account_gates_must_be_disabled")
            if lease is not None and lease.lease_until > now:
                raise HTTPException(status_code=409, detail="account_worker_active")
            strategies = (
                await session.execute(
                    select(TradingViewStrategy).where(TradingViewStrategy.account_id == account_id)
                )
            ).scalars()
            for strategy in strategies:
                strategy.enabled = False
                strategy.version += 1
                strategy.updated_at = now
            account.archived_at = now
            account.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="ACCOUNT_ARCHIVED",
                target_type="account",
                target_id=str(account.id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={"profileName": account.profile_name},
            )
        return {"id": str(account_id), "archived": True}

    @app.put("/api/v1/accounts/{account_id}/assignments")
    async def assign_account(
        account_id: UUID, body: AssignmentBody, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or await session.get(PlatformUser, body.user_id) is None:
                raise HTTPException(status_code=404, detail="assignment_target_not_found")
            row = (
                await session.execute(
                    select(AccountAssignment).where(
                        AccountAssignment.account_id == account_id,
                        AccountAssignment.user_id == body.user_id,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = AccountAssignment(
                    id=uuid4(),
                    user_id=body.user_id,
                    **_account_scope(account),
                    permission=body.permission,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.permission, row.updated_at = body.permission, now
            await append_audit(
                session,
                actor=actor,
                action="ACCOUNT_ASSIGNED",
                target_type="account",
                target_id=str(account_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"userId": str(body.user_id), "permission": body.permission},
            )
        return {
            "accountId": str(account_id),
            "userId": str(body.user_id),
            "permission": body.permission,
        }

    @app.get("/api/v1/admin/account-assignments")
    async def list_account_assignments(request: Request) -> dict[str, object]:
        await admin(request)
        async with database.transaction() as session:
            rows = (
                await session.execute(
                    select(AccountAssignment, Account.profile_name, PlatformUser.email)
                    .join(Account, Account.id == AccountAssignment.account_id)
                    .join(PlatformUser, PlatformUser.id == AccountAssignment.user_id)
                    .order_by(Account.profile_name, PlatformUser.email)
                )
            ).all()
            return {
                "assignments": [
                    {
                        "id": str(row.id),
                        "accountId": str(row.account_id),
                        "accountName": account_name,
                        "userId": str(row.user_id),
                        "userEmail": email,
                        "permission": row.permission,
                        "updatedAt": _utc(row.updated_at),
                    }
                    for row, account_name, email in rows
                ]
            }

    @app.delete("/api/v1/accounts/{account_id}/assignments/{user_id}")
    async def remove_account_assignment(
        account_id: UUID, user_id: UUID, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.scalar(
                select(AccountAssignment)
                .where(
                    AccountAssignment.account_id == account_id,
                    AccountAssignment.user_id == user_id,
                )
                .with_for_update()
            )
            if row is None:
                raise HTTPException(status_code=404, detail="assignment_not_found")
            if row.permission == "manage":
                other_managers = await session.scalar(
                    select(func.count(AccountAssignment.id)).where(
                        AccountAssignment.account_id == account_id,
                        AccountAssignment.permission == "manage",
                        AccountAssignment.id != row.id,
                    )
                )
                if int(other_managers or 0) == 0:
                    raise HTTPException(status_code=409, detail="last_account_manager")
            await session.delete(row)
            await append_audit(
                session,
                actor=actor,
                action="ACCOUNT_ASSIGNMENT_REMOVED",
                target_type="account",
                target_id=str(account_id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={"userId": str(user_id), "removedAt": _utc(now)},
            )
        return {"accountId": str(account_id), "userId": str(user_id), "removed": True}

    @app.post("/api/v1/accounts/{account_id}/credentials")
    async def replace_credentials(
        account_id: UUID, body: CredentialBody, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None:
                raise HTTPException(status_code=404, detail="account_not_found")
            current = await session.scalar(
                select(func.max(CredentialSecretReference.credential_version)).where(
                    CredentialSecretReference.account_id == account_id
                )
            )
            version = int(current or 0) + 1
        stored = await secret_store.put(
            account_id=account_id,
            version=version,
            api_key=body.api_key,
            api_secret=body.api_secret,
        )
        fingerprint = hashlib.sha256(body.api_key.encode("utf-8")).hexdigest()[:12]
        try:
            async with database.transaction() as session:
                account = await session.get(Account, account_id)
                if account is None:
                    raise HTTPException(status_code=404, detail="account_not_found")
                now = datetime.now(UTC)
                credential = CredentialVersion(
                    id=uuid4(),
                    account_id=account.id,
                    region=account.region,
                    environment=account.environment,
                    mode=account.mode,
                    credential_version=version,
                    credential_slot=f"DELTA_{account.region.upper()}_{account.environment.upper()}",
                    fingerprint_hint=fingerprint,
                    observed_external_user_id=None,
                    observed_external_account_id=None,
                    binding_ref=None,
                    probe_ref=None,
                    reconciliation_ref=None,
                    recorded_at=now,
                )
                session.add(credential)
                # The account's current-version FK points at this row. Materialize
                # it before updating the account to avoid unit-of-work ordering
                # through the existing account/credential cycle.
                await session.flush()
                session.add(
                    CredentialSecretReference(
                        id=uuid4(),
                        **_account_scope(account),
                        credential_version=version,
                        secret_arn=stored.arn,
                        fingerprint_hint=fingerprint,
                        status="pending_verification",
                        created_by_user_id=actor.profile_id,
                        created_at=now,
                        revoked_at=None,
                    )
                )
                account.current_credential_version = version
                account.updated_at = now
                control = (
                    await session.execute(
                        select(AccountLiveControl).where(
                            AccountLiveControl.account_id == account.id
                        )
                    )
                ).scalar_one()
                control.credential_state = "pending"
                control.reconciliation_state = "unknown"
                control.entries_enabled = False
                control.exits_enabled = False
                control.verified_at = None
                control.reconciled_at = None
                control.last_error_code = None
                control.updated_at = now
                await append_audit(
                    session,
                    actor=actor,
                    action="CREDENTIAL_REPLACED",
                    target_type="account",
                    target_id=str(account.id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"version": version, "status": "pending_verification"},
                )
        except BaseException:
            await secret_store.quarantine(stored.arn)
            raise
        return {
            "accountId": str(account_id),
            "credentialVersion": version,
            "fingerprintHint": fingerprint,
            "status": "pending_verification",
        }

    @app.post("/api/v1/accounts/{account_id}/verify")
    async def verify_account(account_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or account.current_credential_version is None:
                raise HTTPException(status_code=409, detail="credentials_not_configured")
            reference = (
                await session.execute(
                    select(CredentialSecretReference).where(
                        CredentialSecretReference.account_id == account.id,
                        CredentialSecretReference.credential_version
                        == account.current_credential_version,
                    )
                )
            ).scalar_one_or_none()
            if reference is None or reference.status == "revoked":
                raise HTTPException(status_code=409, detail="credentials_not_configured")
            secret_arn = reference.secret_arn
            environment = account.environment
            credential_version = account.current_credential_version
        failure_code: str | None
        evidence: DeltaIdentityEvidence | None = None
        try:
            api_key, api_secret = await secret_store.read(secret_arn)
            try:
                evidence = await verify_delta_credentials(
                    environment=environment,
                    api_key=api_key,
                    api_secret=api_secret,
                )
            finally:
                api_key = ""
                api_secret = ""
        except DeltaVerificationRejected:
            failure_code = "credential_or_ip_rejected"
        except (DeltaVerificationUnavailable, RuntimeError):
            failure_code = "verification_unavailable"
        else:
            failure_code = None
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or account.current_credential_version != credential_version:
                raise HTTPException(status_code=409, detail="credential_revision_changed")
            reference = (
                await session.execute(
                    select(CredentialSecretReference).where(
                        CredentialSecretReference.account_id == account.id,
                        CredentialSecretReference.credential_version == credential_version,
                    )
                )
            ).scalar_one()
            credential = (
                await session.execute(
                    select(CredentialVersion).where(
                        CredentialVersion.account_id == account.id,
                        CredentialVersion.credential_version == credential_version,
                    )
                )
            ).scalar_one()
            control = (
                await session.execute(
                    select(AccountLiveControl).where(AccountLiveControl.account_id == account.id)
                )
            ).scalar_one()
            now = datetime.now(UTC)
            control.entries_enabled = False
            control.exits_enabled = False
            control.reconciliation_state = "unknown"
            control.reconciled_at = None
            control.updated_at = now
            if failure_code is not None:
                control.credential_state = "failed"
                control.last_error_code = failure_code
                reference.status = "pending_verification"
                await append_audit(
                    session,
                    actor=actor,
                    action="CREDENTIAL_VERIFICATION",
                    target_type="account",
                    target_id=str(account.id),
                    outcome="REJECTED",
                    request_id=request_id,
                    details={"errorCode": failure_code},
                )
                result = {
                    "accountId": str(account.id),
                    "verified": False,
                    "errorCode": failure_code,
                }
            else:
                if evidence is None:
                    raise HTTPException(status_code=503, detail="verification_unavailable")
                control.credential_state = "verified"
                control.verified_at = now
                control.last_error_code = None
                reference.status = "verified"
                credential.observed_external_user_id = evidence.external_user_id
                account.external_user_id = evidence.external_user_id
                account.identity_verified_at = now
                account.updated_at = now
                await append_audit(
                    session,
                    actor=actor,
                    action="CREDENTIAL_VERIFICATION",
                    target_type="account",
                    target_id=str(account.id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"credentialVersion": credential_version},
                )
                result = {"accountId": str(account.id), "verified": True, "errorCode": None}
        if failure_code == "verification_unavailable":
            raise HTTPException(status_code=503, detail=failure_code)
        if failure_code is not None:
            raise HTTPException(status_code=422, detail=failure_code)
        return result

    @app.post("/api/v1/accounts/{account_id}/reconcile")
    async def reconcile_account(account_id: UUID, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = UUID(_request_id(request))
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        async with database.transaction() as session:
            previous = (
                await session.execute(
                    select(PrivateReconciliationSnapshot).where(
                        PrivateReconciliationSnapshot.account_id == account_id,
                        PrivateReconciliationSnapshot.request_id == request_id,
                    )
                )
            ).scalar_one_or_none()
            if previous is not None:
                return {
                    "accountId": str(account_id),
                    "outcome": previous.outcome,
                    "complete": previous.complete,
                    "foreignProductIds": json.loads(previous.foreign_product_ids),
                    "balanceCount": previous.balance_count,
                    "positionCount": previous.position_count,
                    "openOrderCount": previous.open_order_count,
                    "observedAt": _utc(previous.observed_at),
                }
            account = await session.get(Account, account_id)
            if account is None or account.current_credential_version is None:
                raise HTTPException(status_code=409, detail="credentials_not_configured")
            control = (
                await session.execute(
                    select(AccountLiveControl).where(AccountLiveControl.account_id == account.id)
                )
            ).scalar_one()
            if control.credential_state != "verified" or account.external_user_id is None:
                raise HTTPException(status_code=409, detail="credentials_not_verified")
            reference = (
                await session.execute(
                    select(CredentialSecretReference).where(
                        CredentialSecretReference.account_id == account.id,
                        CredentialSecretReference.credential_version
                        == account.current_credential_version,
                        CredentialSecretReference.status == "verified",
                    )
                )
            ).scalar_one_or_none()
            snapshot = await session.scalar(
                select(CatalogueSnapshot)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            if reference is None or snapshot is None:
                raise HTTPException(status_code=409, detail="reconciliation_prerequisite_missing")
            allowed_ids = frozenset(
                int(value)
                for value in (
                    await session.scalars(
                        select(CatalogueProduct.product_id).where(
                            CatalogueProduct.snapshot_id == snapshot.id
                        )
                    )
                ).all()
            )
            if not allowed_ids:
                raise HTTPException(status_code=409, detail="catalogue_not_ready")
            credential_version = account.current_credential_version
            secret_arn = reference.secret_arn
            external_user_id = account.external_user_id
            control.reconciliation_state = "running"
            control.entries_enabled = False
            control.exits_enabled = False
            control.last_error_code = None
            control.updated_at = datetime.now(UTC)
        try:
            api_key, api_secret = await secret_store.read(secret_arn)
            try:
                evidence = await read_private_reconciliation(
                    api_key=api_key,
                    api_secret=api_secret,
                    expected_user_id=external_user_id,
                    allowed_product_ids=allowed_ids,
                )
            finally:
                api_key = ""
                api_secret = ""
        except (ReconciliationReadError, RuntimeError):
            async with database.transaction() as session:
                control = (
                    await session.execute(
                        select(AccountLiveControl).where(
                            AccountLiveControl.account_id == account_id
                        )
                    )
                ).scalar_one()
                control.reconciliation_state = "degraded"
                control.entries_enabled = False
                control.exits_enabled = False
                control.last_error_code = "reconciliation_unavailable"
                control.updated_at = datetime.now(UTC)
                await append_audit(
                    session,
                    actor=actor,
                    action="PRIVATE_RECONCILIATION",
                    target_type="account",
                    target_id=str(account_id),
                    outcome="UNAVAILABLE",
                    request_id=str(request_id),
                    details={"errorCode": "reconciliation_unavailable"},
                )
            raise HTTPException(status_code=503, detail="reconciliation_unavailable") from None
        outcome = "ready" if evidence.complete and not evidence.foreign_product_ids else "blocked"
        observed_at = datetime.now(UTC)
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or account.current_credential_version != credential_version:
                raise HTTPException(status_code=409, detail="credential_revision_changed")
            control = (
                await session.execute(
                    select(AccountLiveControl).where(AccountLiveControl.account_id == account.id)
                )
            ).scalar_one()
            session.add(
                PrivateReconciliationSnapshot(
                    id=uuid4(),
                    **_account_scope(account),
                    credential_version=credential_version,
                    request_id=request_id,
                    balance_count=evidence.balance_count,
                    position_count=evidence.position_count,
                    open_order_count=evidence.open_order_count,
                    fill_count=evidence.fill_count,
                    wallet_transaction_count=evidence.wallet_transaction_count,
                    foreign_product_ids=json.dumps(evidence.foreign_product_ids),
                    complete=evidence.complete,
                    content_sha256=evidence.content_sha256,
                    outcome=outcome,
                    balances_payload=evidence.balances_payload,
                    positions_payload=evidence.positions_payload,
                    open_orders_payload=evidence.open_orders_payload,
                    fills_payload=evidence.fills_payload,
                    wallet_transactions_payload=evidence.wallet_transactions_payload,
                    observed_at=observed_at,
                )
            )
            control.reconciliation_state = outcome
            control.entries_enabled = False
            control.exits_enabled = False
            control.reconciled_at = observed_at
            control.last_error_code = None if outcome == "ready" else "foreign_or_incomplete_state"
            control.updated_at = observed_at
            await append_audit(
                session,
                actor=actor,
                action="PRIVATE_RECONCILIATION",
                target_type="account",
                target_id=str(account.id),
                outcome=outcome.upper(),
                request_id=str(request_id),
                details={
                    "credentialVersion": credential_version,
                    "complete": evidence.complete,
                    "foreignProductCount": len(evidence.foreign_product_ids),
                },
            )
        return {
            "accountId": str(account_id),
            "outcome": outcome,
            "complete": evidence.complete,
            "foreignProductIds": list(evidence.foreign_product_ids),
            "balanceCount": evidence.balance_count,
            "positionCount": evidence.position_count,
            "openOrderCount": evidence.open_order_count,
            "fillCount": evidence.fill_count,
            "walletTransactionCount": evidence.wallet_transaction_count,
            "observedAt": _utc(observed_at),
        }

    @app.get("/api/v1/accounts/{account_id}/state")
    async def account_state(
        account_id: UUID,
        request: Request,
        view: Literal["full", "orders", "positions"] = "full",
    ) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            control = (
                await session.execute(
                    select(AccountLiveControl).where(AccountLiveControl.account_id == account_id)
                )
            ).scalar_one_or_none()
            lease = (
                await session.execute(
                    select(PrivateWorkerLease).where(PrivateWorkerLease.account_id == account_id)
                )
            ).scalar_one_or_none()
            snapshot_columns = [
                PrivateReconciliationSnapshot.id,
                PrivateReconciliationSnapshot.observed_at,
                PrivateReconciliationSnapshot.credential_version,
                PrivateReconciliationSnapshot.outcome,
                PrivateReconciliationSnapshot.worker_owner_id,
                PrivateReconciliationSnapshot.worker_generation,
            ]
            if view in ("full", "orders"):
                snapshot_columns.extend(
                    (
                        PrivateReconciliationSnapshot.open_orders_payload,
                        PrivateReconciliationSnapshot.fills_payload,
                    )
                )
            if view in ("full", "positions"):
                snapshot_columns.extend(
                    (
                        PrivateReconciliationSnapshot.balances_payload,
                        PrivateReconciliationSnapshot.positions_payload,
                        PrivateReconciliationSnapshot.wallet_transactions_payload,
                    )
                )
            row = (
                await session.execute(
                    select(PrivateReconciliationSnapshot)
                    .options(load_only(*snapshot_columns))
                    .where(PrivateReconciliationSnapshot.account_id == account_id)
                    .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if (
                row is None
                or control is None
                or (view in ("full", "positions") and row.balances_payload is None)
                or (view in ("full", "positions") and row.positions_payload is None)
                or (view in ("full", "orders") and row.open_orders_payload is None)
                or (view in ("full", "orders") and row.fills_payload is None)
                or (view in ("full", "positions") and row.wallet_transactions_payload is None)
            ):
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            reconciled_at = control.reconciled_at
            if reconciled_at is None:
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            now = datetime.now(UTC)
            age_seconds = max(0, int((now - reconciled_at).total_seconds()))
            fresh_until = reconciled_at + timedelta(seconds=60)
            lease_active = lease is not None and lease.lease_until > now
            fence_matches = bool(
                lease is not None
                and lease.credential_version == row.credential_version
                and row.worker_owner_id == lease.owner_id
                and row.worker_generation == lease.generation
            )
            fresh = bool(
                age_seconds <= 60
                and control.reconciliation_state == "ready"
                and lease_active
                and fence_matches
                and row.outcome == "ready"
            )
            response: dict[str, object] = {
                "accountId": str(account_id),
                "observedAt": _utc(row.observed_at),
                "reconciledAt": _utc(reconciled_at),
                "freshUntil": _utc(fresh_until),
                "ageSeconds": age_seconds,
                "fresh": fresh,
                "reconciliationState": control.reconciliation_state,
                "leaseActive": lease_active,
                "leaseUntil": None if lease is None else _utc(lease.lease_until),
                "credentialVersion": row.credential_version,
            }
            if view in ("full", "orders"):
                response["openOrders"] = json.loads(row.open_orders_payload or "[]")
                response["fills"] = json.loads(row.fills_payload or "[]")
            if view in ("full", "positions"):
                response["balances"] = json.loads(row.balances_payload or "[]")
                response["positions"] = json.loads(row.positions_payload or "[]")
                response["walletTransactions"] = json.loads(row.wallet_transactions_payload or "[]")
            return response

    @app.get("/api/v1/performance/{account_id}")
    async def account_performance(account_id: UUID, request: Request) -> dict[str, object]:
        state = await account_state(account_id, request)
        wallet = state["walletTransactions"]
        fills = state["fills"]
        positions = state["positions"]
        if (
            not isinstance(wallet, list)
            or not isinstance(fills, list)
            or not isinstance(positions, list)
        ):
            raise HTTPException(status_code=409, detail="account_state_not_ready")
        totals: dict[str, Decimal] = {}
        for row in wallet:
            if not isinstance(row, dict) or type(row.get("transaction_type")) is not str:
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            try:
                amount = Decimal(str(row.get("amount")))
            except InvalidOperation:
                raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            if not amount.is_finite():
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            kind = str(row["transaction_type"])
            totals[kind] = totals.get(kind, Decimal(0)) + amount
        net = sum(totals.values(), Decimal(0))
        unrealized = sum(
            (_payload_decimal(row, "unrealized_pnl") for row in positions if isinstance(row, dict)),
            Decimal(0),
        )
        return {
            "accountId": str(account_id),
            "observedAt": state["observedAt"],
            "fresh": state["fresh"],
            "fillCount": len(fills),
            "netWalletChange": format(net, "f"),
            "funding": format(totals.get("funding", Decimal(0)), "f"),
            "commission": format(totals.get("commission", Decimal(0)), "f"),
            "liquidationFees": format(totals.get("liquidation_fee", Decimal(0)), "f"),
            "settlement": format(totals.get("settlement", Decimal(0)), "f"),
            "unrealizedPnl": format(unrealized, "f"),
            "totals": {key: format(value, "f") for key, value in sorted(totals.items())},
            "fills": fills[:500],
        }

    @app.get("/api/v1/dashboard/overview")
    async def dashboard_overview(request: Request) -> dict[str, object]:
        actor = await principal(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            query = (
                select(Account, AccountLiveControl)
                .join(AccountLiveControl, AccountLiveControl.account_id == Account.id)
                .where(Account.archived_at.is_(None))
            )
            if actor.role != "admin":
                query = query.join(
                    AccountAssignment, AccountAssignment.account_id == Account.id
                ).where(AccountAssignment.user_id == actor.profile_id)
            accounts = (await session.execute(query.order_by(Account.profile_name))).all()
            cards: list[dict[str, object]] = []
            total_available = Decimal(0)
            total_wallet = Decimal(0)
            total_margin = Decimal(0)
            total_unrealized = Decimal(0)
            total_positions = 0
            total_orders = 0
            total_gtt = 0
            for account, control in accounts:
                snapshot = await session.scalar(
                    select(PrivateReconciliationSnapshot)
                    .where(PrivateReconciliationSnapshot.account_id == account.id)
                    .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                    .limit(1)
                )
                balances = [] if snapshot is None else _payload_list(snapshot.balances_payload)
                positions = [] if snapshot is None else _payload_list(snapshot.positions_payload)
                orders = [] if snapshot is None else _payload_list(snapshot.open_orders_payload)
                available = sum(
                    (_payload_decimal(row, "available_balance") for row in balances), Decimal(0)
                )
                wallet_balance = sum(
                    (_payload_decimal(row, "balance") for row in balances), Decimal(0)
                )
                blocked = sum(
                    (_payload_decimal(row, "blocked_margin") for row in balances), Decimal(0)
                )
                unrealized = sum(
                    (_payload_decimal(row, "unrealized_pnl") for row in positions), Decimal(0)
                )
                active_gtt = int(
                    await session.scalar(
                        select(func.count())
                        .select_from(GttOrder)
                        .where(
                            GttOrder.account_id == account.id,
                            GttOrder.status.in_(("armed", "triggered")),
                        )
                    )
                    or 0
                )
                observed = None if snapshot is None else snapshot.observed_at
                reconciled = control.reconciled_at
                fresh = bool(
                    reconciled is not None
                    and reconciled >= now - timedelta(seconds=60)
                    and control.reconciliation_state == "ready"
                )
                card = {
                    "accountId": str(account.id),
                    "profileName": account.profile_name,
                    "availableBalance": format(available, "f"),
                    "walletBalance": format(wallet_balance, "f"),
                    "usedMargin": format(blocked, "f"),
                    "unrealizedPnl": format(unrealized, "f"),
                    "positionCount": len(positions),
                    "openOrderCount": len(orders),
                    "activeGttCount": active_gtt,
                    "fresh": fresh,
                    "observedAt": None if observed is None else _utc(observed),
                }
                cards.append(card)
                total_available += available
                total_wallet += wallet_balance
                total_margin += blocked
                total_unrealized += unrealized
                total_positions += len(positions)
                total_orders += len(orders)
                total_gtt += active_gtt
        return {
            "observedAt": _utc(now),
            "fresh": bool(cards) and all(bool(card["fresh"]) for card in cards),
            "totals": {
                "availableBalance": format(total_available, "f"),
                "walletBalance": format(total_wallet, "f"),
                "usedMargin": format(total_margin, "f"),
                "unrealizedPnl": format(total_unrealized, "f"),
                "positions": total_positions,
                "openOrders": total_orders,
                "activeGtt": total_gtt,
            },
            "accounts": cards,
        }

    @app.get("/api/v1/positions")
    async def normalized_positions(
        request: Request,
        account_id: UUID,
        symbol: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        sort: str = "newest",
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, object]:
        if page < 1 or not 1 <= page_size <= 100 or sort not in {"newest", "oldest"}:
            raise HTTPException(status_code=400, detail="invalid_pagination")
        state = await account_state(account_id, request)
        return _page_payload_rows(
            state["positions"],
            symbol=symbol,
            status=None,
            order_type=None,
            date_from=date_from,
            date_to=date_to,
            sort=sort,
            page=page,
            page_size=page_size,
        ) | {"accountId": str(account_id), "fresh": state["fresh"]}

    @app.get("/api/v1/orders")
    async def normalized_orders(
        request: Request,
        account_id: UUID,
        symbol: str | None = None,
        status: str | None = None,
        order_type: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        sort: str = "newest",
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, object]:
        if page < 1 or not 1 <= page_size <= 100 or sort not in {"newest", "oldest"}:
            raise HTTPException(status_code=400, detail="invalid_pagination")
        state = await account_state(account_id, request)
        return _page_payload_rows(
            state["openOrders"],
            symbol=symbol,
            status=status,
            order_type=order_type,
            date_from=date_from,
            date_to=date_to,
            sort=sort,
            page=page,
            page_size=page_size,
        ) | {"accountId": str(account_id), "fresh": state["fresh"]}

    @app.get("/api/v1/fills")
    async def normalized_fills(
        request: Request,
        account_id: UUID,
        symbol: str | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        sort: str = "newest",
        page: int = 1,
        page_size: int = 25,
    ) -> dict[str, object]:
        if page < 1 or not 1 <= page_size <= 100 or sort not in {"newest", "oldest"}:
            raise HTTPException(status_code=400, detail="invalid_pagination")
        state = await account_state(account_id, request)
        return _page_payload_rows(
            state["fills"],
            symbol=symbol,
            status=None,
            order_type=None,
            date_from=date_from,
            date_to=date_to,
            sort=sort,
            page=page,
            page_size=page_size,
        ) | {"accountId": str(account_id), "fresh": state["fresh"]}

    @app.get("/api/v1/notifications")
    async def current_notifications(request: Request) -> dict[str, object]:
        actor = await principal(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            query = (
                select(Account, AccountLiveControl, PrivateWorkerLease, AccountRiskPolicy)
                .outerjoin(AccountLiveControl, AccountLiveControl.account_id == Account.id)
                .outerjoin(PrivateWorkerLease, PrivateWorkerLease.account_id == Account.id)
                .outerjoin(AccountRiskPolicy, AccountRiskPolicy.account_id == Account.id)
            )
            if actor.role != "admin":
                query = query.join(
                    AccountAssignment, AccountAssignment.account_id == Account.id
                ).where(AccountAssignment.user_id == actor.profile_id)
            rows = (await session.execute(query.order_by(Account.profile_name))).all()
            findings: dict[str, tuple[Account | None, str, str, str, str]] = {}
            for account, control, lease, risk in rows:
                account_findings: list[tuple[str, str, str]] = []
                if control is None or control.credential_state != "verified":
                    account_findings.append(
                        ("critical", "credentials", "Delta credentials are not verified")
                    )
                if control is None or control.reconciliation_state != "ready":
                    account_findings.append(
                        ("critical", "reconciliation", "Private reconciliation is not ready")
                    )
                elif control.reconciled_at is None or control.reconciled_at < now - timedelta(
                    seconds=60
                ):
                    account_findings.append(
                        ("critical", "reconciliation_stale", "Private reconciliation is stale")
                    )
                if lease is None or lease.lease_until <= now:
                    account_findings.append(
                        ("critical", "worker_lease", "No active private worker lease")
                    )
                risk_status = risk_health(risk)
                if not risk_status["riskValid"]:
                    account_findings.append(
                        ("warning", "risk_policy", str(risk_status["entryBlockReason"]))
                    )
                if control is not None and control.last_error_code is not None:
                    account_findings.append(
                        ("critical", control.last_error_code, "Account control reported an error")
                    )
                for severity, code, message in account_findings:
                    key = f"{account.id}:{code}"
                    findings[key] = (
                        account,
                        account.profile_name,
                        severity,
                        code,
                        message,
                    )
            newest_quote = await session.scalar(select(func.max(MarketQuote.observed_at)))
            if newest_quote is None or newest_quote < now - timedelta(seconds=15):
                findings["platform:market_feed_stale"] = (
                    None,
                    "Platform",
                    "critical",
                    "market_feed_stale",
                    "Delta public market feed is unavailable or stale",
                )
            existing = {
                row.finding_key: row
                for row in (
                    await session.scalars(
                        select(PlatformNotification).where(
                            PlatformNotification.finding_key.in_(findings)
                        )
                    )
                ).all()
            }
            for key, (account, account_name, severity, code, message) in findings.items():
                notification = existing.get(key)
                if notification is None:
                    session.add(
                        PlatformNotification(
                            id=uuid4(),
                            finding_key=key,
                            **_optional_account_scope(account),
                            account_name=account_name,
                            severity=severity,
                            code=code,
                            message=message,
                            first_observed_at=now,
                            last_observed_at=now,
                        )
                    )
                else:
                    notification.account_name = account_name
                    notification.severity = severity
                    notification.message = message
                    notification.last_observed_at = now
                    if notification.resolved_at is not None:
                        notification.first_observed_at = now
                        notification.resolved_at = None
                        notification.acknowledged_at = None
                        notification.acknowledged_by_user_id = None
            if actor.role == "admin":
                active_rows = (
                    await session.scalars(
                        select(PlatformNotification).where(
                            PlatformNotification.resolved_at.is_(None)
                        )
                    )
                ).all()
                for notification in active_rows:
                    if notification.finding_key not in findings:
                        notification.resolved_at = now
            await session.flush()
            visible = select(PlatformNotification).where(PlatformNotification.resolved_at.is_(None))
            if actor.role != "admin":
                visible = visible.outerjoin(
                    AccountAssignment,
                    AccountAssignment.account_id == PlatformNotification.account_id,
                ).where(
                    (PlatformNotification.account_id.is_(None))
                    | (AccountAssignment.user_id == actor.profile_id)
                )
            notifications = (
                await session.scalars(
                    visible.order_by(
                        PlatformNotification.severity,
                        PlatformNotification.last_observed_at.desc(),
                    )
                )
            ).all()
            return {
                "notifications": [
                    {
                        "id": str(row.id),
                        "accountId": str(row.account_id) if row.account_id else None,
                        "accountName": row.account_name,
                        "severity": row.severity,
                        "code": row.code,
                        "message": row.message,
                        "observedAt": _utc(row.last_observed_at),
                        "firstObservedAt": _utc(row.first_observed_at),
                        "acknowledgedAt": (
                            _utc(row.acknowledged_at) if row.acknowledged_at else None
                        ),
                    }
                    for row in notifications
                ],
                "generatedAt": _utc(now),
            }

    @app.post("/api/v1/notifications/{notification_id}/acknowledge")
    async def acknowledge_notification(
        notification_id: UUID, request: Request
    ) -> dict[str, object]:
        require_csrf(request)
        actor = await admin(request, mutation=True)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.get(PlatformNotification, notification_id)
            if row is None or row.resolved_at is not None:
                raise HTTPException(status_code=404, detail="notification_not_found")
            row.acknowledged_at = now
            row.acknowledged_by_user_id = actor.profile_id
            await append_audit(
                session,
                actor=actor,
                action="NOTIFICATION_ACKNOWLEDGED",
                target_type="notification",
                target_id=str(notification_id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
            )
            return {"id": str(row.id), "acknowledgedAt": _utc(now)}

    @app.get("/api/v1/settings")
    async def get_general_settings(request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            rows = (
                await session.execute(
                    select(ApplicationSetting).where(
                        ApplicationSetting.key.in_(
                            ("operations_contact_email", "display_timezone")
                        ),
                        ApplicationSetting.sensitive.is_(False),
                    )
                )
            ).scalars()
            values = {row.key: row.value for row in rows}
        return {
            "venue": "Delta Exchange India",
            "region": "india",
            "environment": "prod",
            "mode": "LIVE",
            "operationsContactEmail": values.get("operations_contact_email", ""),
            "displayTimezone": values.get("display_timezone", "UTC"),
            "editable": actor.role == "admin",
        }

    @app.put("/api/v1/settings")
    async def update_general_settings(
        body: GeneralSettingsBody, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        if re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", body.operations_contact_email) is None:
            raise HTTPException(status_code=400, detail="invalid_operations_contact")
        now = datetime.now(UTC)
        updates = {
            "operations_contact_email": body.operations_contact_email.casefold(),
            "display_timezone": body.display_timezone,
        }
        async with database.transaction() as session:
            for key, value in updates.items():
                row = await session.scalar(
                    select(ApplicationSetting).where(ApplicationSetting.key == key)
                )
                if row is None:
                    session.add(
                        ApplicationSetting(
                            id=uuid4(),
                            key=key,
                            value=value,
                            sensitive=False,
                            updated_by_user_id=actor.profile_id,
                            updated_at=now,
                        )
                    )
                else:
                    row.value = value
                    row.sensitive = False
                    row.updated_by_user_id = actor.profile_id
                    row.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="GENERAL_SETTINGS_UPDATED",
                target_type="platform",
                target_id="general",
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={"displayTimezone": body.display_timezone},
            )
        return {"updated": True}

    @app.get("/api/v1/infrastructure/ec2")
    async def get_ec2_control(request: Request) -> dict[str, object]:
        await admin(request)
        try:
            value = await infrastructure.status()
        except InfrastructureControlUnavailable:
            raise HTTPException(
                status_code=503, detail="infrastructure_control_unavailable"
            ) from None
        return {
            "enabled": value.enabled,
            "startTime": value.start_time,
            "stopTime": value.stop_time,
            "timezone": value.timezone,
            "instanceState": value.instance_state,
        }

    @app.put("/api/v1/infrastructure/ec2/schedule")
    async def update_ec2_schedule(body: Ec2ScheduleBody, request: Request) -> dict[str, object]:
        # Schedule maintenance is an authenticated admin operation, but unlike an
        # immediate instance stop it is not a destructive action that needs the
        # separate 15-minute reauthentication window.  Keep the mutation's
        # same-origin/CSRF protection explicitly while allowing an established
        # admin session to maintain the daily schedule.
        require_csrf(request)
        actor = await admin(request)
        if body.start_time >= body.stop_time:
            raise HTTPException(status_code=400, detail="invalid_schedule_window")
        try:
            value = await infrastructure.update(
                enabled=body.enabled,
                start_time=body.start_time,
                stop_time=body.stop_time,
            )
        except (InfrastructureControlUnavailable, ValueError):
            raise HTTPException(status_code=503, detail="schedule_update_failed") from None
        async with database.transaction() as session:
            await append_audit(
                session,
                actor=actor,
                action="EC2_SCHEDULE_UPDATED",
                target_type="infrastructure",
                target_id="production-instance",
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={
                    "enabled": body.enabled,
                    "startTime": body.start_time,
                    "stopTime": body.stop_time,
                    "timezone": "Asia/Kolkata",
                },
            )
        return {
            "enabled": value.enabled,
            "startTime": value.start_time,
            "stopTime": value.stop_time,
            "timezone": value.timezone,
            "instanceState": value.instance_state,
        }

    @app.post("/api/v1/infrastructure/ec2/stop", status_code=202)
    async def stop_ec2(body: Ec2StopBody, request: Request) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        if not await safe_to_stop(database):
            raise HTTPException(status_code=409, detail="unsafe_to_stop")
        async with database.transaction() as session:
            await append_audit(
                session,
                actor=actor,
                action="EC2_STOP_REQUESTED",
                target_type="infrastructure",
                target_id="production-instance",
                outcome="SUCCEEDED",
                request_id=_request_id(request),
            )
        try:
            await infrastructure.stop()
        except InfrastructureControlUnavailable:
            raise HTTPException(
                status_code=503, detail="infrastructure_control_unavailable"
            ) from None
        return {"status": "stopping"}

    async def market_products_payload() -> dict[str, object]:
        now = datetime.now(UTC)
        async with database.transaction() as session:
            snapshot = (
                await session.execute(
                    select(CatalogueSnapshot)
                    .where(
                        CatalogueSnapshot.region == "india",
                        CatalogueSnapshot.environment == "prod",
                    )
                    .order_by(desc(CatalogueSnapshot.validated_at))
                    .limit(1)
                )
            ).scalar_one_or_none()
            if snapshot is None:
                return {"snapshot": None, "products": []}
            rows = (
                await session.execute(
                    select(CatalogueProduct, MarketQuote)
                    .outerjoin(
                        MarketQuote,
                        and_(
                            MarketQuote.product_id == CatalogueProduct.product_id,
                            MarketQuote.region == snapshot.region,
                            MarketQuote.environment == snapshot.environment,
                        ),
                    )
                    .where(CatalogueProduct.snapshot_id == snapshot.id)
                    .order_by(CatalogueProduct.symbol)
                )
            ).all()
            products = []
            for product_row, quote in rows:
                product = product_row.to_product()
                products.append(
                    {
                        "productId": product.id,
                        "symbol": product.symbol,
                        "contractType": product.contract_type.value,
                        "state": product.state.value,
                        "onlyReduceOnlyOrdersAllowed": product.only_reduce_only_orders_allowed,
                        "contractValue": str(product.contract_value),
                        "contractUnitCurrency": product.contract_unit_currency,
                        "tickSize": str(product.tick_size),
                        "initialMargin": (
                            None if product.initial_margin is None else str(product.initial_margin)
                        ),
                        "maintenanceMargin": (
                            None
                            if product.maintenance_margin is None
                            else str(product.maintenance_margin)
                        ),
                        "defaultLeverage": (
                            None
                            if product.default_leverage is None
                            else str(product.default_leverage)
                        ),
                        "tradingStatus": product.trading_status.value,
                        "markPrice": None if quote is None else quote.mark_price,
                        "bestBid": None if quote is None else quote.best_bid,
                        "bestAsk": None if quote is None else quote.best_ask,
                        "observedAt": None if quote is None else _utc(quote.observed_at),
                        "receivedAt": None if quote is None else _utc(quote.updated_at),
                        "quoteFresh": bool(
                            quote is not None and quote.updated_at >= now - timedelta(seconds=30)
                        ),
                    }
                )
            return {
                "snapshot": {
                    "revision": snapshot.revision,
                    "environment": snapshot.environment,
                    "validatedAt": _utc(snapshot.validated_at),
                    "freshUntil": _utc(snapshot.fresh_until),
                    "fresh": snapshot.fresh_until >= now,
                },
                "products": products,
            }

    async def market_change_token() -> str:
        """Return a small projection version without materializing every product."""

        async with database.transaction() as session:
            snapshot = (
                await session.execute(
                    select(CatalogueSnapshot.id, CatalogueSnapshot.environment)
                    .where(
                        CatalogueSnapshot.region == "india",
                        CatalogueSnapshot.environment == "prod",
                    )
                    .order_by(desc(CatalogueSnapshot.validated_at))
                    .limit(1)
                )
            ).one_or_none()
            if snapshot is None:
                return "empty"
            newest_quote = await session.scalar(
                select(func.max(MarketQuote.updated_at)).where(
                    MarketQuote.region == "india",
                    MarketQuote.environment == snapshot.environment,
                )
            )
            quote_revision = _utc(newest_quote) if newest_quote is not None else "none"
            return f"{snapshot.id}:{quote_revision}"

    @app.get("/api/v1/market/products")
    async def market_products(request: Request) -> dict[str, object]:
        await principal(request)
        return await market_products_payload()

    @app.get("/api/v1/market/stream")
    async def market_stream(request: Request) -> StreamingResponse:
        """Push changed local WebSocket projections without browser polling.

        The public worker remains Delta's sole WebSocket consumer.  This
        same-origin SSE bridge emits only when the persisted projection
        changes and sends a cheap heartbeat while idle.
        """

        await principal(request)

        def events() -> AsyncIterator[str]:
            return market_events(
                market_products_payload,
                lambda: subscribe_json(MARKET_CHANNEL),
                request.is_disconnected,
            )

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    @app.get("/api/v1/accounts/stream")
    async def account_stream(request: Request) -> StreamingResponse:
        """Notify assigned users when a private account projection changes."""
        actor = await principal(request)
        async with database.transaction() as session:
            allowed = set(
                await session.scalars(
                    select(AccountAssignment.account_id).where(
                        AccountAssignment.user_id == actor.profile_id
                    )
                )
            )

        async def events() -> AsyncIterator[str]:
            yield "event: ready\ndata: {}\n\n"
            try:
                async for payload in subscribe_json(ACCOUNT_CHANNEL):
                    if await request.is_disconnected():
                        return
                    try:
                        account_id = UUID(str(payload.get("accountId", "")))
                    except ValueError:
                        continue
                    if actor.role != "admin" and account_id not in allowed:
                        continue
                    encoded = json.dumps(payload, separators=(",", ":"))
                    yield f"event: account\ndata: {encoded}\n\n"
            except asyncio.CancelledError:
                raise
            except Exception:
                while not await request.is_disconnected():
                    yield "event: heartbeat\ndata: {}\n\n"
                    await asyncio.sleep(5)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Connection": "keep-alive",
            },
        )

    async def default_watchlist_group(session: AsyncSession, user_id: UUID) -> WatchlistGroup:
        row = await session.scalar(
            select(WatchlistGroup)
            .where(WatchlistGroup.user_id == user_id)
            .order_by(WatchlistGroup.position, WatchlistGroup.created_at)
            .limit(1)
        )
        if row is not None:
            return row
        now = datetime.now(UTC)
        row = WatchlistGroup(
            id=uuid4(),
            user_id=user_id,
            name="Watchlist 1",
            position=0,
            created_at=now,
            updated_at=now,
        )
        session.add(row)
        await session.flush()
        return row

    @app.get("/api/v1/market/watchlists")
    async def watchlist_groups(request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await default_watchlist_group(session, actor.profile_id)
            groups = list(
                (
                    await session.execute(
                        select(WatchlistGroup)
                        .where(WatchlistGroup.user_id == actor.profile_id)
                        .order_by(WatchlistGroup.position, WatchlistGroup.created_at)
                    )
                ).scalars()
            )
            items = list(
                (
                    await session.execute(
                        select(WatchlistItem)
                        .where(
                            WatchlistItem.user_id == actor.profile_id,
                            WatchlistItem.active.is_(True),
                        )
                        .order_by(WatchlistItem.group_id, WatchlistItem.position)
                    )
                ).scalars()
            )
            by_group: dict[UUID, list[dict[str, object]]] = {}
            for item in items:
                by_group.setdefault(item.group_id, []).append(
                    {
                        "id": str(item.id),
                        "symbol": item.symbol,
                        "productId": item.product_id,
                        "position": item.position,
                    }
                )
            return {
                "groups": [
                    {
                        "id": str(group.id),
                        "name": group.name,
                        "position": group.position,
                        "items": by_group.get(group.id, []),
                    }
                    for group in groups
                ]
            }

    @app.post("/api/v1/market/watchlists")
    async def create_watchlist_group(
        body: WatchlistGroupBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        name = " ".join(body.name.strip().split())
        if _PROFILE.fullmatch(name) is None:
            raise HTTPException(status_code=400, detail="invalid_watchlist_name")
        now = datetime.now(UTC)
        try:
            async with database.transaction() as session:
                count = await session.scalar(
                    select(func.count())
                    .select_from(WatchlistGroup)
                    .where(WatchlistGroup.user_id == actor.profile_id)
                )
                if int(count or 0) >= 7:
                    raise HTTPException(status_code=409, detail="watchlist_limit_reached")
                row = WatchlistGroup(
                    id=uuid4(),
                    user_id=actor.profile_id,
                    name=name,
                    position=int(count or 0),
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await append_audit(
                    session,
                    actor=actor,
                    action="WATCHLIST_GROUP_CREATED",
                    target_type="watchlist_group",
                    target_id=str(row.id),
                    outcome="SUCCEEDED",
                    request_id=_request_id(request),
                )
        except IntegrityError:
            raise HTTPException(status_code=409, detail="watchlist_name_exists") from None
        return {"id": str(row.id), "name": row.name, "position": row.position, "items": []}

    @app.patch("/api/v1/market/watchlists/{group_id}")
    async def rename_watchlist_group(
        group_id: UUID, body: WatchlistGroupBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        name = " ".join(body.name.strip().split())
        if _PROFILE.fullmatch(name) is None:
            raise HTTPException(status_code=400, detail="invalid_watchlist_name")
        try:
            async with database.transaction() as session:
                row = await session.scalar(
                    select(WatchlistGroup).where(
                        WatchlistGroup.id == group_id,
                        WatchlistGroup.user_id == actor.profile_id,
                    )
                )
                if row is None:
                    raise HTTPException(status_code=404, detail="watchlist_not_found")
                row.name = name
                row.updated_at = datetime.now(UTC)
        except IntegrityError:
            raise HTTPException(status_code=409, detail="watchlist_name_exists") from None
        return {"id": str(group_id), "name": name}

    @app.delete("/api/v1/market/watchlists/{group_id}")
    async def delete_watchlist_group(group_id: UUID, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        async with database.transaction() as session:
            groups = list(
                (
                    await session.execute(
                        select(WatchlistGroup)
                        .where(WatchlistGroup.user_id == actor.profile_id)
                        .order_by(WatchlistGroup.position)
                        .with_for_update()
                    )
                ).scalars()
            )
            row = next((group for group in groups if group.id == group_id), None)
            if row is None:
                raise HTTPException(status_code=404, detail="watchlist_not_found")
            if len(groups) == 1:
                raise HTTPException(status_code=409, detail="last_watchlist_required")
            items = (
                await session.execute(
                    select(WatchlistItem).where(WatchlistItem.group_id == group_id)
                )
            ).scalars()
            for item in items:
                await session.delete(item)
            await session.delete(row)
        return {"id": str(group_id), "deleted": True}

    @app.put("/api/v1/market/watchlists/{group_id}/items")
    async def add_watchlist_group_item(
        group_id: UUID, body: WatchlistGroupItemBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            group = await session.scalar(
                select(WatchlistGroup).where(
                    WatchlistGroup.id == group_id,
                    WatchlistGroup.user_id == actor.profile_id,
                )
            )
            if group is None:
                raise HTTPException(status_code=404, detail="watchlist_not_found")
            row = await session.scalar(
                select(WatchlistItem).where(
                    WatchlistItem.group_id == group_id,
                    WatchlistItem.symbol == body.symbol,
                )
            )
            if row is None:
                row = WatchlistItem(
                    id=uuid4(),
                    user_id=actor.profile_id,
                    group_id=group_id,
                    symbol=body.symbol,
                    product_id=body.product_id,
                    active=True,
                    position=body.position,
                    created_at=now,
                )
                session.add(row)
            else:
                row.active = True
                row.product_id = body.product_id
                row.position = body.position
        return {"id": str(row.id), "symbol": row.symbol, "productId": row.product_id}

    @app.delete("/api/v1/market/watchlists/{group_id}/items/{item_id}")
    async def delete_watchlist_group_item(
        group_id: UUID, item_id: UUID, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        async with database.transaction() as session:
            row = await session.scalar(
                select(WatchlistItem).where(
                    WatchlistItem.id == item_id,
                    WatchlistItem.group_id == group_id,
                    WatchlistItem.user_id == actor.profile_id,
                )
            )
            if row is None:
                raise HTTPException(status_code=404, detail="watchlist_item_not_found")
            await session.delete(row)
        return {"id": str(item_id), "deleted": True}

    @app.get("/api/v1/market/watchlist")
    async def watchlist(request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            rows = (
                await session.execute(
                    select(WatchlistItem)
                    .where(
                        WatchlistItem.user_id == actor.profile_id, WatchlistItem.active.is_(True)
                    )
                    .order_by(WatchlistItem.position, WatchlistItem.created_at)
                )
            ).scalars()
            return {
                "items": [
                    {"id": str(row.id), "symbol": row.symbol, "productId": row.product_id}
                    for row in rows
                ]
            }

    @app.put("/api/v1/market/watchlist")
    async def upsert_watchlist(body: WatchlistBody, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            group = await default_watchlist_group(session, actor.profile_id)
            row = (
                await session.execute(
                    select(WatchlistItem).where(
                        WatchlistItem.user_id == actor.profile_id,
                        WatchlistItem.group_id == group.id,
                        WatchlistItem.symbol == body.symbol,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                row = WatchlistItem(
                    id=uuid4(),
                    user_id=actor.profile_id,
                    group_id=group.id,
                    symbol=body.symbol,
                    product_id=body.product_id,
                    active=True,
                    position=0,
                    created_at=now,
                )
                session.add(row)
            else:
                row.active, row.product_id = True, body.product_id
            await append_audit(
                session,
                actor=actor,
                action="WATCHLIST_UPDATED",
                target_type="product",
                target_id=str(body.product_id),
                outcome="SUCCEEDED",
                request_id=request_id,
            )
            return {"id": str(row.id), "symbol": row.symbol, "productId": row.product_id}

    @app.delete("/api/v1/market/watchlist/{item_id}")
    async def remove_watchlist_item(item_id: UUID, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        async with database.transaction() as session:
            row = await session.scalar(
                select(WatchlistItem).where(
                    WatchlistItem.id == item_id,
                    WatchlistItem.user_id == actor.profile_id,
                )
            )
            if row is None:
                raise HTTPException(status_code=404, detail="watchlist_item_not_found")
            row.active = False
            await append_audit(
                session,
                actor=actor,
                action="WATCHLIST_REMOVED",
                target_type="product",
                target_id=str(row.product_id),
                outcome="SUCCEEDED",
                request_id=request_id,
            )
        return {"removed": True}

    @app.post("/api/v1/trading/previews")
    async def create_order_preview(body: OrderPreviewBody, request: Request) -> dict[str, object]:
        require_manual_trading_allowed()
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = UUID(_request_id(request))
        now = datetime.now(UTC)
        async with database.transaction() as session:
            permission = await account_permission(session, actor, body.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            replay = await session.scalar(
                select(LiveOrderPreview).where(
                    LiveOrderPreview.account_id == body.account_id,
                    LiveOrderPreview.request_id == request_id,
                )
            )
            if replay is not None:
                try:
                    requested_limit = (
                        None if body.limit_price is None else Decimal(body.limit_price)
                    )
                except InvalidOperation:
                    raise HTTPException(status_code=409, detail="idempotency_conflict") from None
                if (
                    replay.product_id != body.product_id
                    or replay.side != body.side
                    or replay.contracts != body.contracts
                    or replay.order_type != body.order_type
                    or replay.reduce_only != body.reduce_only
                    or replay.limit_price != requested_limit
                ):
                    raise HTTPException(status_code=409, detail="idempotency_conflict")
                replay_risk = await session.scalar(
                    select(AccountRiskPolicy).where(AccountRiskPolicy.account_id == body.account_id)
                )
                _require_entry_policy(replay_risk, stage="preview", reduce_only=body.reduce_only)
                return {
                    "previewId": str(replay.id),
                    "accountId": str(replay.account_id),
                    "productId": replay.product_id,
                    "price": str(replay.price),
                    "priceBasis": replay.price_basis,
                    "notional": str(replay.notional),
                    "expiresAt": _utc(replay.expires_at),
                    "dispatchable": True,
                }
            account = await session.get(Account, body.account_id)
            control = await session.scalar(
                select(AccountLiveControl).where(AccountLiveControl.account_id == body.account_id)
            )
            risk = await session.scalar(
                select(AccountRiskPolicy).where(AccountRiskPolicy.account_id == body.account_id)
            )
            _require_entry_policy(risk, stage="preview", reduce_only=body.reduce_only)
            if risk is None and body.reduce_only:
                # Exit evidence uses version zero; this transient object is never saved.
                risk = AccountRiskPolicy(
                    enabled=False,
                    version=0,
                    allowed_product_ids="[]",
                    max_order_notional=Decimal(0),
                    max_position_notional=Decimal(0),
                )
            global_control = await session.get(PlatformLiveControl, "global")
            lease = await session.scalar(
                select(PrivateWorkerLease).where(PrivateWorkerLease.account_id == body.account_id)
            )
            reconciliation = await session.scalar(
                select(PrivateReconciliationSnapshot)
                .where(PrivateReconciliationSnapshot.account_id == body.account_id)
                .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                .limit(1)
            )
            catalogue = await session.scalar(
                select(CatalogueSnapshot)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                    CatalogueSnapshot.fresh_until > now,
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            product_row = (
                None
                if catalogue is None
                else await session.scalar(
                    select(CatalogueProduct).where(
                        CatalogueProduct.snapshot_id == catalogue.id,
                        CatalogueProduct.product_id == body.product_id,
                    )
                )
            )
            quote = await session.scalar(
                select(MarketQuote).where(
                    MarketQuote.region == "india",
                    MarketQuote.environment == "prod",
                    MarketQuote.product_id == body.product_id,
                    MarketQuote.observed_at >= now - timedelta(seconds=15),
                )
            )
            allowed = set() if risk is None else set(json.loads(risk.allowed_product_ids))
            (
                qualification_ready,
                qualification_reason,
                qualification,
                stream_rows,
            ) = await qualification_status(
                session,
                account_id=body.account_id,
                now=now,
            )
            gate_open = bool(
                control and (control.exits_enabled if body.reduce_only else control.entries_enabled)
            )
            ready = (
                account is not None
                and account.mode == "LIVE"
                and account.environment == "prod"
                and account.identity_verified_at is not None
                and control is not None
                and control.credential_state == "verified"
                and control.reconciliation_state == "ready"
                and control.reconciled_at is not None
                and control.reconciled_at >= now - timedelta(seconds=60)
                and gate_open
                and risk is not None
                and (body.reduce_only or body.product_id in allowed)
                and lease is not None
                and lease.lease_until > now
                and reconciliation is not None
                and reconciliation.outcome == "ready"
                and reconciliation.observed_at >= now - timedelta(seconds=60)
                and reconciliation.worker_owner_id == lease.owner_id
                and reconciliation.worker_generation == lease.generation
                and reconciliation.credential_version == lease.credential_version
                and catalogue is not None
                and product_row is not None
                and quote is not None
                and (body.reduce_only or bool(global_control and global_control.entries_enabled))
                and qualification_ready
                and all(
                    row.credential_version == lease.credential_version
                    and row.worker_owner_id == lease.owner_id
                    and row.worker_generation == lease.generation
                    for row in stream_rows
                )
            )
            if not qualification_ready:
                raise HTTPException(status_code=409, detail=qualification_reason)
            if not ready:
                raise HTTPException(status_code=409, detail="order_preview_prerequisites_failed")
            assert account is not None
            assert risk is not None
            assert reconciliation is not None
            assert catalogue is not None
            assert product_row is not None
            assert quote is not None
            assert qualification is not None
            try:
                balances = json.loads(reconciliation.balances_payload or "")
                positions = json.loads(reconciliation.positions_payload or "")
                open_orders = json.loads(reconciliation.open_orders_payload or "")
                wallet = json.loads(reconciliation.wallet_transactions_payload or "")
            except (TypeError, ValueError):
                raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            if (
                not isinstance(balances, list)
                or not isinstance(positions, list)
                or not isinstance(open_orders, list)
                or not isinstance(wallet, list)
            ):
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            if risk.enabled and len(open_orders) >= risk.max_open_orders and not body.reduce_only:
                raise HTTPException(status_code=409, detail="open_order_limit_reached")
            product = product_row.to_product()
            market_price = quote.best_ask if body.side == "buy" else quote.best_bid
            try:
                sizing = evaluate_order_sizing(
                    product=product,
                    contracts=body.contracts,
                    order_type=body.order_type,
                    limit_price=body.limit_price,
                    market_price=market_price,
                    reduce_only=body.reduce_only,
                    max_order_notional=risk.max_order_notional,
                )
            except LiveOrderAdmissionError:
                raise HTTPException(status_code=400, detail="invalid_order_sizing") from None
            if not body.reduce_only:
                try:
                    ensure_sufficient_available_balance(
                        product=product,
                        balances=balances,
                        notional=sizing.notional,
                    )
                except InsufficientAvailableBalanceError:
                    raise HTTPException(
                        status_code=409, detail="insufficient_available_balance"
                    ) from None
                except LiveOrderAdmissionError:
                    raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            signed_position = 0
            for item in positions:
                if isinstance(item, dict) and item.get("product_id") == body.product_id:
                    value = item.get("size")
                    if type(value) is not int:
                        raise HTTPException(status_code=409, detail="account_state_not_ready")
                    signed_position = value
            direction = 1 if body.side == "buy" else -1
            if body.reduce_only and (
                signed_position == 0
                or signed_position * direction >= 0
                or body.contracts > abs(signed_position)
            ):
                raise HTTPException(status_code=409, detail="reduce_only_violation")
            try:
                projected_contracts = projected_position_contracts(
                    positions=positions,
                    open_orders=open_orders,
                    product_id=body.product_id,
                    new_side=body.side,
                    new_contracts=body.contracts,
                    new_reduce_only=body.reduce_only,
                )
            except LiveOrderAdmissionError:
                raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            projected_notional = (
                Decimal(0)
                if projected_contracts == 0
                else position_notional(
                    product=product, contracts=projected_contracts, price=sizing.price
                )
            )
            aggregate_exposure = projected_notional
            for item in positions:
                if not isinstance(item, dict):
                    raise HTTPException(status_code=409, detail="account_state_not_ready")
                other_id = item.get("product_id")
                other_size = item.get("size")
                if (
                    type(other_id) is not int
                    or type(other_size) is not int
                    or other_id == body.product_id
                    or other_size == 0
                ):
                    continue
                other_product = await session.scalar(
                    select(CatalogueProduct).where(
                        CatalogueProduct.snapshot_id == catalogue.id,
                        CatalogueProduct.product_id == other_id,
                    )
                )
                other_quote = await session.scalar(
                    select(MarketQuote).where(
                        MarketQuote.region == "india",
                        MarketQuote.environment == "prod",
                        MarketQuote.product_id == other_id,
                        MarketQuote.observed_at >= now - timedelta(seconds=15),
                    )
                )
                if other_product is None or other_quote is None:
                    raise HTTPException(status_code=409, detail="quote_stale")
                if other_quote.mark_price is None:
                    raise HTTPException(status_code=409, detail="quote_stale")
                aggregate_exposure += position_notional(
                    product=other_product.to_product(),
                    contracts=abs(other_size),
                    price=Decimal(other_quote.mark_price),
                )
            if not body.reduce_only and aggregate_exposure > risk.max_position_notional:
                raise HTTPException(status_code=409, detail="position_limit_exceeded")
            daily_net = Decimal(0)
            for item in wallet:
                if not isinstance(item, dict):
                    raise HTTPException(status_code=409, detail="account_state_not_ready")
                created_at, kind, amount = (
                    item.get("created_at"),
                    item.get("transaction_type"),
                    item.get("amount"),
                )
                if (
                    type(created_at) is str
                    and created_at[:10] == now.date().isoformat()
                    and kind
                    in {"cashflow", "commission", "funding", "liquidation_fee", "settlement"}
                ):
                    try:
                        daily_net += Decimal(str(amount))
                    except InvalidOperation:
                        raise HTTPException(
                            status_code=409, detail="account_state_not_ready"
                        ) from None
            if (
                risk.enabled
                and max(Decimal(0), -daily_net) >= risk.max_daily_loss
                and not body.reduce_only
            ):
                raise HTTPException(status_code=409, detail="daily_loss_limit_reached")
            evidence_values = {
                "accountId": str(body.account_id),
                "catalogue": str(catalogue.id),
                "contracts": body.contracts,
                "notional": str(sizing.notional),
                "price": str(sizing.price),
                "productId": body.product_id,
                "reconciliation": str(reconciliation.id),
                "reduceOnly": body.reduce_only,
                "riskVersion": risk.version,
                "qualification": str(qualification.id),
                "protection": {"stopLossPct": "2", "targetPct": "4", "trailingPct": "1"},
                "side": body.side,
            }
            digest = hashlib.sha256(
                json.dumps(
                    evidence_values, ensure_ascii=True, separators=(",", ":"), sort_keys=True
                ).encode("ascii")
            ).hexdigest()
            preview = LiveOrderPreview(
                id=uuid4(),
                **_account_scope(account),
                created_by_user_id=actor.profile_id,
                request_id=request_id,
                product_id=body.product_id,
                side=body.side,
                contracts=body.contracts,
                order_type=body.order_type,
                limit_price=None if body.limit_price is None else sizing.price,
                reduce_only=body.reduce_only,
                price_basis=sizing.price_basis,
                price=sizing.price,
                notional=sizing.notional,
                catalogue_snapshot_id=catalogue.id,
                reconciliation_snapshot_id=reconciliation.id,
                risk_policy_version=risk.version,
                evidence_sha256=digest,
                created_at=now,
                expires_at=now + timedelta(seconds=15),
            )
            session.add(preview)
            await append_audit(
                session,
                actor=actor,
                action="LIVE_ORDER_PREVIEWED",
                target_type="account",
                target_id=str(body.account_id),
                outcome="SUCCEEDED",
                request_id=str(request_id),
                details={"productId": body.product_id, "reduceOnly": body.reduce_only},
            )
            return {
                "previewId": str(preview.id),
                "accountId": str(body.account_id),
                "productId": body.product_id,
                "price": str(sizing.price),
                "priceBasis": sizing.price_basis,
                "notional": str(sizing.notional),
                "projectedExposure": str(aggregate_exposure),
                "riskHeadroom": str(risk.max_position_notional - aggregate_exposure),
                "quoteAgeSeconds": max(0, int((now - quote.observed_at).total_seconds())),
                "reconciliationAgeSeconds": max(
                    0, int((now - reconciliation.observed_at).total_seconds())
                ),
                "requiredProtection": {
                    "stopLossPct": "2",
                    "targetPct": "4",
                    "trailingOffsetPct": "1",
                },
                "expiresAt": _utc(preview.expires_at),
                "dispatchable": True,
            }

    @app.post("/api/v1/trading/intents")
    async def admit_order_intent(body: OrderIntentBody, request: Request) -> dict[str, object]:
        require_manual_trading_allowed()
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = UUID(_request_id(request))
        now = datetime.now(UTC)
        async with database.transaction() as session:
            preview = await session.get(LiveOrderPreview, body.preview_id, with_for_update=True)
            if preview is None or preview.created_by_user_id != actor.profile_id:
                raise HTTPException(status_code=404, detail="preview_not_found")
            permission = await account_permission(session, actor, preview.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            admission_policy = await session.scalar(
                select(AccountRiskPolicy)
                .where(AccountRiskPolicy.account_id == preview.account_id)
                .with_for_update()
            )
            _require_entry_policy(
                admission_policy, stage="admission", reduce_only=preview.reduce_only
            )
            replay = await session.scalar(
                select(LiveOrderIntent).where(
                    LiveOrderIntent.account_id == preview.account_id,
                    LiveOrderIntent.idempotency_key == request_id,
                )
            )
            if replay is not None:
                if replay.preview_id != preview.id:
                    raise HTTPException(status_code=409, detail="idempotency_conflict")
                return {"intentId": str(replay.id), "status": replay.status, "dispatchable": True}
            used = await session.scalar(
                select(LiveOrderIntent.id).where(LiveOrderIntent.preview_id == preview.id)
            )
            control = await session.scalar(
                select(AccountLiveControl).where(
                    AccountLiveControl.account_id == preview.account_id
                )
            )
            risk = admission_policy
            if (
                not preview.reduce_only
                and risk is not None
                and risk.version != preview.risk_policy_version
            ):
                record_rejection("admission", "risk_policy_changed")
                raise HTTPException(status_code=409, detail="risk_policy_changed")
            lease = await session.scalar(
                select(PrivateWorkerLease).where(
                    PrivateWorkerLease.account_id == preview.account_id
                )
            )
            reconciliation = await session.get(
                PrivateReconciliationSnapshot, preview.reconciliation_snapshot_id
            )
            global_control = await session.get(PlatformLiveControl, "global")
            if (
                used is not None
                or preview.expires_at <= now
                or control is None
                or (
                    not preview.reduce_only
                    and (
                        risk is None
                        or risk.version != preview.risk_policy_version
                        or preview.notional > risk.max_order_notional
                    )
                )
                or control.reconciliation_state != "ready"
                or control.reconciled_at is None
                or control.reconciled_at < now - timedelta(seconds=60)
                or lease is None
                or lease.lease_until <= now
                or reconciliation is None
                or reconciliation.outcome != "ready"
                or reconciliation.observed_at < now - timedelta(seconds=60)
                or reconciliation.worker_owner_id != lease.owner_id
                or reconciliation.worker_generation != lease.generation
                or reconciliation.credential_version != lease.credential_version
                or (preview.reduce_only and not control.exits_enabled)
                or (not preview.reduce_only and not control.entries_enabled)
                or (
                    not preview.reduce_only
                    and (global_control is None or not global_control.entries_enabled)
                )
            ):
                raise HTTPException(status_code=409, detail="preview_expired_or_invalidated")
            intent_id = uuid4()
            digest = hashlib.sha256(
                f"{intent_id}:{preview.id}:{preview.evidence_sha256}".encode("ascii")
            ).hexdigest()
            session.add(
                LiveOrderIntent(
                    id=intent_id,
                    account_id=preview.account_id,
                    region=preview.region,
                    environment=preview.environment,
                    mode=preview.mode,
                    preview_id=preview.id,
                    created_by_user_id=actor.profile_id,
                    idempotency_key=request_id,
                    status="ADMITTED",
                    intent_sha256=digest,
                    created_at=now,
                )
            )
            client_order_id = make_live_client_order_id(
                _database_uuid(preview.account_id), intent_id
            )
            request_sha256 = hashlib.sha256(
                f"submission:v1:{intent_id}:{client_order_id}:{preview.evidence_sha256}".encode(
                    "ascii"
                )
            ).hexdigest()
            session.add(
                LiveOrderSubmission(
                    id=uuid4(),
                    account_id=preview.account_id,
                    region=preview.region,
                    environment=preview.environment,
                    mode=preview.mode,
                    intent_id=intent_id,
                    client_order_id=client_order_id,
                    status="PENDING",
                    request_sha256=request_sha256,
                    prepared_request_payload=None,
                    prepared_request_sha256=None,
                    worker_owner_id=None,
                    worker_generation=None,
                    credential_version=None,
                    claim_until=None,
                    attempt_number=0,
                    exchange_order_id=None,
                    last_error_code=None,
                    sent_at=None,
                    resolved_at=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="LIVE_ORDER_INTENT_ADMITTED",
                target_type="intent",
                target_id=str(intent_id),
                outcome="SUCCEEDED",
                request_id=str(request_id),
                details={"previewId": str(preview.id)},
            )
        try:
            await publish_json(
                ORDER_CHANNEL,
                {
                    "accountId": str(preview.account_id),
                    "intentId": str(intent_id),
                    "publishedAt": _utc(datetime.now(UTC)),
                },
            )
        except Exception:
            _LOGGER.warning("order_wakeup_publish_failed", account_id=str(preview.account_id))
        return {"intentId": str(intent_id), "status": "ADMITTED", "dispatchable": True}

    @app.get("/api/v1/trading/actions")
    async def list_order_actions(request: Request, account_id: UUID) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            rows = (
                await session.execute(
                    select(LiveOrderAction)
                    .where(LiveOrderAction.account_id == account_id)
                    .order_by(desc(LiveOrderAction.created_at))
                    .limit(500)
                )
            ).scalars()
            return {
                "actions": [
                    {
                        "id": str(row.id),
                        "action": row.action.lower(),
                        "orderId": row.order_id,
                        "productId": row.product_id,
                        "targetSize": row.target_size,
                        "targetLimitPrice": (
                            None if row.target_limit_price is None else str(row.target_limit_price)
                        ),
                        "status": row.status,
                        "lastErrorCode": row.last_error_code,
                        "createdAt": _utc(row.created_at),
                        "resolvedAt": (None if row.resolved_at is None else _utc(row.resolved_at)),
                    }
                    for row in rows
                ]
            }

    @app.get("/api/v1/accounts/{account_id}/order-intents")
    async def list_account_order_intents(account_id: UUID, request: Request) -> dict[str, object]:
        """Return sanitized local dispatch state so admitted orders are never hidden."""
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            rows = (
                await session.execute(
                    select(LiveOrderIntent, LiveOrderPreview, LiveOrderSubmission)
                    .join(LiveOrderPreview, LiveOrderPreview.id == LiveOrderIntent.preview_id)
                    .join(LiveOrderSubmission, LiveOrderSubmission.intent_id == LiveOrderIntent.id)
                    .where(
                        LiveOrderIntent.account_id == account_id,
                        LiveOrderIntent.hidden_at.is_(None),
                    )
                    .order_by(desc(LiveOrderIntent.created_at))
                    .limit(100)
                )
            ).all()
            latest_catalogue_id = await session.scalar(
                select(CatalogueSnapshot.id)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            product_ids = {preview.product_id for _, preview, _ in rows}
            symbols = (
                {
                    row.product_id: row.symbol
                    for row in await session.execute(
                        select(CatalogueProduct.product_id, CatalogueProduct.symbol).where(
                            CatalogueProduct.snapshot_id == latest_catalogue_id,
                            CatalogueProduct.product_id.in_(product_ids),
                        )
                    )
                }
                if latest_catalogue_id is not None and product_ids
                else {}
            )
            return {
                "intents": [
                    {
                        "intentId": str(intent.id),
                        "productId": preview.product_id,
                        "symbol": symbols.get(preview.product_id, f"Product {preview.product_id}"),
                        "side": preview.side,
                        "contracts": preview.contracts,
                        "orderType": preview.order_type,
                        "price": str(preview.price),
                        "intentStatus": intent.status,
                        "submissionStatus": submission.status,
                        **(
                            uncertainty_status(submission.sent_at, now=datetime.now(UTC))
                            if submission.status == "UNCERTAIN"
                            else {}
                        ),
                        "exchangeOrderId": submission.exchange_order_id,
                        "exchangeOrderState": submission.exchange_order_state,
                        "exchangeSize": submission.exchange_order_size,
                        "exchangeUnfilledSize": submission.exchange_unfilled_size,
                        "exchangeFilledSize": (
                            None
                            if submission.exchange_order_size is None
                            or submission.exchange_unfilled_size is None
                            else submission.exchange_order_size - submission.exchange_unfilled_size
                        ),
                        "exchangeCancellationReason": submission.exchange_cancellation_reason,
                        "errorCode": submission.last_error_code,
                        "createdAt": _utc(intent.created_at),
                        "updatedAt": _utc(submission.updated_at),
                        "sentAt": (
                            None if submission.sent_at is None else _utc(submission.sent_at)
                        ),
                        "resolvedAt": (
                            None if submission.resolved_at is None else _utc(submission.resolved_at)
                        ),
                        "queueMilliseconds": _elapsed_milliseconds(
                            intent.created_at, submission.sent_at
                        ),
                        "acknowledgementMilliseconds": _elapsed_milliseconds(
                            submission.sent_at, submission.resolved_at
                        ),
                        "totalMilliseconds": _elapsed_milliseconds(
                            intent.created_at, submission.resolved_at
                        ),
                    }
                    for intent, preview, submission in rows
                ]
            }

    @app.post("/api/v1/accounts/{account_id}/order-intents/{intent_id}/cancel")
    async def cancel_unclaimed_order_intent(
        account_id: UUID, intent_id: UUID, request: Request
    ) -> dict[str, object]:
        """Cancel an admitted order only if the worker has not claimed it yet."""
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = UUID(_request_id(request))
        now = datetime.now(UTC)
        async with database.transaction() as session:
            permission = await account_permission(session, actor, account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")

            # Match the worker's lease -> submission lock order. If the worker
            # wins the race, this sees CLAIMED and refuses the uncertain cancel.
            lease = await session.scalar(
                select(PrivateWorkerLease)
                .where(PrivateWorkerLease.account_id == account_id)
                .with_for_update()
            )
            submission = await session.scalar(
                select(LiveOrderSubmission)
                .where(
                    LiveOrderSubmission.account_id == account_id,
                    LiveOrderSubmission.intent_id == intent_id,
                )
                .with_for_update()
            )
            if submission is None:
                raise HTTPException(status_code=404, detail="order_intent_not_found")
            if submission.status != "PENDING":
                raise HTTPException(status_code=409, detail="submission_already_claimed")
            account = await session.get(Account, account_id)
            if account is None:
                raise HTTPException(status_code=404, detail="account_not_found")
            if account.current_credential_version is None:
                raise HTTPException(status_code=409, detail="credential_not_configured")
            fence = (
                SubmissionFence(
                    _database_uuid(lease.owner_id),
                    lease.generation,
                    lease.credential_version,
                )
                if lease is not None
                else SubmissionFence(
                    _database_uuid(actor.profile_id),
                    1,
                    account.current_credential_version,
                )
            )
            try:
                # A PENDING row has no persisted fence; the locked current
                # lease becomes its fence atomically as it transitions to BLOCKED.
                require_transition(
                    current=submission.status,
                    target="BLOCKED",
                    stored_fence=fence,
                    actor_fence=fence,
                )
            except LiveSubmissionTransitionError:
                raise HTTPException(status_code=409, detail="submission_not_cancellable") from None

            sequence = (
                int(
                    await session.scalar(
                        select(func.coalesce(func.max(LiveOrderSubmissionEvent.sequence), 0)).where(
                            LiveOrderSubmissionEvent.submission_id == submission.id
                        )
                    )
                    or 0
                )
                + 1
            )
            digest = submission_event_sha256(
                submission_id=_database_uuid(submission.id),
                sequence=sequence,
                from_status="PENDING",
                to_status="BLOCKED",
                fence=fence,
                occurred_at=now,
            )
            submission.status = "BLOCKED"
            submission.worker_owner_id = fence.owner_id
            submission.worker_generation = fence.generation
            submission.credential_version = fence.credential_version
            submission.claim_until = lease.lease_until if lease is not None else now
            submission.last_error_code = "cancelled_before_dispatch"
            submission.resolved_at = now
            submission.updated_at = now
            session.add(
                LiveOrderSubmissionEvent(
                    id=uuid4(),
                    submission_id=_database_uuid(submission.id),
                    account_id=account_id,
                    region=submission.region,
                    environment=submission.environment,
                    mode=submission.mode,
                    sequence=sequence,
                    from_status="PENDING",
                    to_status="BLOCKED",
                    worker_owner_id=fence.owner_id,
                    worker_generation=fence.generation,
                    credential_version=fence.credential_version,
                    evidence_sha256=digest,
                    occurred_at=now,
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="LIVE_ORDER_CANCELLED_BEFORE_DISPATCH",
                target_type="live_order_intent",
                target_id=str(intent_id),
                outcome="SUCCEEDED",
                request_id=str(request_id),
                details={"account_id": str(account_id), "submission_id": str(submission.id)},
            )
            return {
                "intentId": str(intent_id),
                "submissionId": str(submission.id),
                "status": "BLOCKED",
                "errorCode": "cancelled_before_dispatch",
            }

    @app.post("/api/v1/accounts/{account_id}/order-intents/{intent_id}/resolve-uncertain")
    async def resolve_uncertain_order_intent(
        account_id: UUID,
        intent_id: UUID,
        body: ResolveUncertainOrderBody,
        request: Request,
    ) -> dict[str, object]:
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            permission = await account_permission(session, actor, account_id)
            if actor.role != "admin" or permission == "view":
                raise HTTPException(status_code=403, detail="owner_permission_required")
            intent = await session.scalar(
                select(LiveOrderIntent)
                .where(
                    LiveOrderIntent.id == intent_id,
                    LiveOrderIntent.account_id == account_id,
                )
                .with_for_update()
            )
            submission = (
                None
                if intent is None
                else await session.scalar(
                    select(LiveOrderSubmission)
                    .where(LiveOrderSubmission.intent_id == intent_id)
                    .with_for_update()
                )
            )
            snapshot = await session.scalar(
                select(PrivateReconciliationSnapshot)
                .where(PrivateReconciliationSnapshot.account_id == account_id)
                .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                .limit(1)
            )
            if intent is None or submission is None:
                raise HTTPException(status_code=404, detail="order_intent_not_found")
            if submission.status != "UNCERTAIN":
                raise HTTPException(status_code=409, detail="submission_not_uncertain")
            if (
                snapshot is None
                or snapshot.outcome != "ready"
                or snapshot.observed_at < now - timedelta(seconds=60)
            ):
                raise HTTPException(status_code=409, detail="fresh_reconciliation_required")
            try:
                open_orders = json.loads(snapshot.open_orders_payload or "[]")
                fills = json.loads(snapshot.fills_payload or "[]")
            except (TypeError, ValueError):
                raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            if not isinstance(open_orders, list) or not isinstance(fills, list):
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            exchange_id = submission.exchange_order_id
            positive_order = any(
                isinstance(row, dict)
                and (
                    row.get("client_order_id") == submission.client_order_id
                    or (exchange_id is not None and row.get("id") == exchange_id)
                )
                for row in open_orders
            )
            positive_fill = any(
                isinstance(row, dict)
                and exchange_id is not None
                and row.get("order_id") == exchange_id
                for row in fills
            )
            if positive_order or positive_fill:
                raise HTTPException(status_code=409, detail="delta_execution_evidence_present")
            if (
                submission.worker_owner_id is None
                or submission.worker_generation is None
                or submission.credential_version is None
            ):
                # A pre-claim/legacy uncertain row has no worker fence to use
                # for a state transition. The owner's explicit Delta check may
                # still hide it; the immutable submission and audit are kept.
                intent.hidden_at = now
                intent.hidden_by_user_id = actor.profile_id
                await append_audit(
                    session,
                    actor=actor,
                    action="LIVE_ORDER_UNCERTAIN_HIDDEN",
                    target_type="live_order_intent",
                    target_id=str(intent_id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={
                        "accountId": str(account_id),
                        "resolution": body.resolution,
                        "deltaChecked": body.delta_checked,
                        "snapshotId": str(snapshot.id),
                        "reason": "submission_fence_missing",
                    },
                )
                return {"intentId": str(intent_id), "status": "UNCERTAIN", "hidden": True}
            fence = SubmissionFence(
                _database_uuid(submission.worker_owner_id),
                submission.worker_generation,
                submission.credential_version,
            )
            require_transition(
                current="UNCERTAIN",
                target="BLOCKED",
                stored_fence=fence,
                actor_fence=fence,
            )
            sequence = (
                int(
                    await session.scalar(
                        select(func.coalesce(func.max(LiveOrderSubmissionEvent.sequence), 0)).where(
                            LiveOrderSubmissionEvent.submission_id == submission.id
                        )
                    )
                    or 0
                )
                + 1
            )
            digest = submission_event_sha256(
                submission_id=_database_uuid(submission.id),
                sequence=sequence,
                from_status="UNCERTAIN",
                to_status="BLOCKED",
                fence=fence,
                occurred_at=now,
            )
            submission.status = "BLOCKED"
            submission.last_error_code = "owner_resolved_not_executed"
            submission.resolved_at = now
            submission.updated_at = now
            intent.hidden_at = now
            intent.hidden_by_user_id = actor.profile_id
            session.add(
                LiveOrderSubmissionEvent(
                    id=uuid4(),
                    submission_id=submission.id,
                    account_id=account_id,
                    region=submission.region,
                    environment=submission.environment,
                    mode=submission.mode,
                    sequence=sequence,
                    from_status="UNCERTAIN",
                    to_status="BLOCKED",
                    worker_owner_id=fence.owner_id,
                    worker_generation=fence.generation,
                    credential_version=fence.credential_version,
                    evidence_sha256=digest,
                    occurred_at=now,
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="LIVE_ORDER_UNCERTAIN_RESOLVED",
                target_type="live_order_intent",
                target_id=str(intent_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={
                    "accountId": str(account_id),
                    "resolution": body.resolution,
                    "deltaChecked": body.delta_checked,
                    "snapshotId": str(snapshot.id),
                },
            )
        return {"intentId": str(intent_id), "status": "BLOCKED", "hidden": True}

    @app.delete("/api/v1/accounts/{account_id}/order-intents/{intent_id}")
    async def hide_cancelled_order_intent(
        account_id: UUID, intent_id: UUID, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            permission = await account_permission(session, actor, account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            intent = await session.scalar(
                select(LiveOrderIntent)
                .where(
                    LiveOrderIntent.id == intent_id,
                    LiveOrderIntent.account_id == account_id,
                )
                .with_for_update()
            )
            submission = (
                None
                if intent is None
                else await session.scalar(
                    select(LiveOrderSubmission).where(LiveOrderSubmission.intent_id == intent_id)
                )
            )
            if intent is None or submission is None:
                raise HTTPException(status_code=404, detail="order_intent_not_found")
            if submission.status not in {"BLOCKED", "REJECTED", "ACCEPTED"}:
                raise HTTPException(status_code=409, detail="order_intent_not_hideable")
            intent.hidden_at = now
            intent.hidden_by_user_id = actor.profile_id
            await append_audit(
                session,
                actor=actor,
                action="LIVE_ORDER_HIDDEN",
                target_type="live_order_intent",
                target_id=str(intent_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"accountId": str(account_id)},
            )
        return {"intentId": str(intent_id), "hidden": True}

    @app.post("/api/v1/trading/actions")
    async def create_order_action(body: OrderActionBody, request: Request) -> dict[str, object]:
        if body.action != "cancel":
            require_manual_trading_allowed()
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = UUID(_request_id(request))
        now = datetime.now(UTC)
        if body.action == "cancel" and (body.size is not None or body.limit_price is not None):
            raise HTTPException(status_code=400, detail="invalid_cancel_shape")
        if body.action == "modify" and body.size is None:
            raise HTTPException(status_code=400, detail="invalid_modify_shape")
        async with database.transaction() as session:
            permission = await account_permission(session, actor, body.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            replay = await session.scalar(
                select(LiveOrderAction).where(
                    LiveOrderAction.account_id == body.account_id,
                    LiveOrderAction.idempotency_key == request_id,
                )
            )
            if replay is not None:
                if (
                    replay.action != body.action.upper()
                    or replay.order_id != body.order_id
                    or replay.product_id != body.product_id
                ):
                    raise HTTPException(status_code=409, detail="idempotency_conflict")
                return {"actionId": str(replay.id), "status": replay.status}
            account = await session.get(Account, body.account_id)
            control = await session.scalar(
                select(AccountLiveControl).where(AccountLiveControl.account_id == body.account_id)
            )
            lease = await session.scalar(
                select(PrivateWorkerLease).where(PrivateWorkerLease.account_id == body.account_id)
            )
            reconciliation = await session.scalar(
                select(PrivateReconciliationSnapshot)
                .where(PrivateReconciliationSnapshot.account_id == body.account_id)
                .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                .limit(1)
            )
            if (
                account is None
                or account.environment != "prod"
                or account.mode != "LIVE"
                or account.identity_verified_at is None
                or control is None
                or control.credential_state != "verified"
                or control.reconciliation_state != "ready"
                or control.reconciled_at is None
                or control.reconciled_at < now - timedelta(seconds=60)
                or lease is None
                or lease.lease_until <= now
                or reconciliation is None
                or reconciliation.outcome != "ready"
                or reconciliation.observed_at < now - timedelta(seconds=60)
                or reconciliation.worker_owner_id != lease.owner_id
                or reconciliation.worker_generation != lease.generation
                or reconciliation.credential_version != lease.credential_version
            ):
                raise HTTPException(status_code=409, detail="account_state_not_ready")
            try:
                open_orders = json.loads(reconciliation.open_orders_payload or "")
            except (TypeError, ValueError):
                raise HTTPException(status_code=409, detail="account_state_not_ready") from None
            if not isinstance(open_orders, list):
                raise HTTPException(status_code=409, detail="account_state_not_ready")

            def positive_int(value: object) -> int | None:
                if type(value) is int and value > 0:
                    return value
                if type(value) is str and value.isascii() and value.isdigit():
                    parsed = int(value)
                    return parsed if parsed > 0 else None
                return None

            target_order: dict[str, object] | None = None
            for candidate in open_orders:
                if not isinstance(candidate, dict):
                    raise HTTPException(status_code=409, detail="account_state_not_ready")
                if positive_int(candidate.get("id")) == body.order_id:
                    target_order = candidate
                    break
            if (
                target_order is None
                or positive_int(target_order.get("product_id")) != body.product_id
            ):
                raise HTTPException(status_code=409, detail="open_order_not_found")
            target_size: int | None = None
            target_price: Decimal | None = None
            if body.action == "modify":
                current_size = positive_int(target_order.get("size"))
                unfilled_size = positive_int(target_order.get("unfilled_size"))
                if current_size is None or unfilled_size is None or body.size is None:
                    raise HTTPException(status_code=409, detail="account_state_not_ready")
                already_filled = current_size - unfilled_size
                if body.size < max(1, already_filled) or body.size > current_size:
                    raise HTTPException(status_code=409, detail="modify_must_not_increase_risk")
                if not control.entries_enabled and target_order.get("reduce_only") is not True:
                    raise HTTPException(status_code=409, detail="entry_gate_closed")
                target_size = body.size
                if body.limit_price is not None:
                    product_row = await session.scalar(
                        select(CatalogueProduct)
                        .join(
                            CatalogueSnapshot,
                            CatalogueSnapshot.id == CatalogueProduct.snapshot_id,
                        )
                        .where(
                            CatalogueSnapshot.region == "india",
                            CatalogueSnapshot.environment == "prod",
                            CatalogueSnapshot.fresh_until > now,
                            CatalogueProduct.product_id == body.product_id,
                        )
                        .order_by(desc(CatalogueSnapshot.validated_at))
                        .limit(1)
                    )
                    try:
                        target_price = Decimal(body.limit_price)
                    except InvalidOperation:
                        raise HTTPException(status_code=400, detail="invalid_limit_price") from None
                    if (
                        product_row is None
                        or not target_price.is_finite()
                        or target_price <= 0
                        or target_price % product_row.to_product().tick_size != 0
                    ):
                        raise HTTPException(status_code=400, detail="invalid_limit_price")
            payload_values: dict[str, object] = {
                "id": body.order_id,
                "product_id": body.product_id,
            }
            if body.action == "modify":
                payload_values["size"] = target_size
                if target_price is not None:
                    payload_values["limit_price"] = format(target_price, "f")
            payload = json.dumps(
                payload_values, ensure_ascii=True, separators=(",", ":"), sort_keys=True
            )
            digest = hashlib.sha256(payload.encode("ascii")).hexdigest()
            action = LiveOrderAction(
                id=uuid4(),
                **_account_scope(account),
                created_by_user_id=actor.profile_id,
                idempotency_key=request_id,
                action=body.action.upper(),
                order_id=body.order_id,
                product_id=body.product_id,
                target_size=target_size,
                target_limit_price=target_price,
                request_payload=payload,
                request_sha256=digest,
                status="PENDING",
                worker_owner_id=None,
                worker_generation=None,
                credential_version=None,
                exchange_response_sha256=None,
                last_error_code=None,
                sent_at=None,
                resolved_at=None,
                version=1,
                created_at=now,
                updated_at=now,
            )
            session.add(action)
            await append_audit(
                session,
                actor=actor,
                action=f"LIVE_ORDER_{action.action}_QUEUED",
                target_type="order",
                target_id=str(body.order_id),
                outcome="SUCCEEDED",
                request_id=str(request_id),
                details={"accountId": str(body.account_id), "productId": body.product_id},
            )
            return {"actionId": str(action.id), "status": action.status}

    @app.get("/api/v1/risk/{account_id}")
    async def get_risk_policy(account_id: UUID, request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            now = datetime.now(UTC)
            qualified, qualification_reason, evidence, _ = await qualification_status(
                session,
                account_id=account_id,
                now=now,
            )
            row = await session.scalar(
                select(AccountRiskPolicy).where(AccountRiskPolicy.account_id == account_id)
            )
            if row is None:
                return {
                    "accountId": str(account_id),
                    "configured": False,
                    "policy": None,
                    "qualified": qualified,
                    "qualificationReason": qualification_reason,
                    "qualificationWindowHours": LIVE_QUALIFICATION_WINDOW_HOURS,
                    "qualificationEvidenceCreatedAt": None
                    if evidence is None
                    else _utc(evidence.created_at),
                }
            return {
                "accountId": str(account_id),
                "configured": True,
                "qualified": qualified,
                "qualificationReason": qualification_reason,
                "qualificationWindowHours": LIVE_QUALIFICATION_WINDOW_HOURS,
                "qualificationEvidenceCreatedAt": None
                if evidence is None
                else _utc(evidence.created_at),
                "policy": {
                    "version": row.version,
                    "maxOrderNotional": str(row.max_order_notional),
                    "maxPositionNotional": str(row.max_position_notional),
                    "maxDailyLoss": str(row.max_daily_loss),
                    "maxOpenOrders": row.max_open_orders,
                    "maxInflightSignals": row.max_inflight_signals,
                    "limitCurrency": row.limit_currency,
                    "usdInrRate": str(deployment_policy().policy_conversion_rate),
                    "storedPolicyConversionRate": str(row.usd_inr_rate),
                    "policyConversionRate": str(deployment_policy().policy_conversion_rate),
                    "conversionRateLabel": "policy conversion rate",
                    "maxOrderLimitInr": str(row.max_order_limit_inr),
                    "maxPositionLimitInr": str(row.max_position_limit_inr),
                    "maxDailyLossLimitInr": str(row.max_daily_loss_limit_inr),
                    "allowedProductIds": json.loads(row.allowed_product_ids),
                    "productScopeMode": row.product_scope_mode,
                    "enabled": row.enabled,
                    "autoActivationEnabled": row.auto_activation_enabled,
                    "updatedAt": _utc(row.updated_at),
                },
            }

    @app.put("/api/v1/risk/{account_id}")
    async def put_risk_policy(
        account_id: UUID, body: RiskPolicyBody, request: Request
    ) -> dict[str, object]:
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        product_ids = tuple(sorted(set(body.allowed_product_ids)))
        if (
            (body.product_scope_mode == "SELECTED" and not product_ids)
            or len(product_ids) != len(body.allowed_product_ids)
            or any(value <= 0 for value in product_ids)
        ):
            raise HTTPException(status_code=400, detail="invalid_product_scope")
        inr_limits = (
            _save_policy_decimal(body.max_order_notional, "max_order_limit_inr"),
            _save_policy_decimal(body.max_position_notional, "max_position_limit_inr"),
            _save_policy_decimal(body.max_daily_loss, "max_daily_loss_limit_inr"),
        )
        usd_inr_rate = deployment_policy().policy_conversion_rate
        if _positive_decimal(body.usd_inr_rate) != usd_inr_rate:
            raise HTTPException(status_code=409, detail="risk_policy_conversion_rate_mismatch")
        limits = tuple(value / usd_inr_rate for value in inr_limits)
        candidate_policy = SimpleNamespace(
            enabled=True,
            usd_inr_rate=usd_inr_rate,
            max_order_notional=limits[0],
            max_position_notional=limits[1],
            max_daily_loss=limits[2],
            max_order_limit_inr=inr_limits[0],
            max_position_limit_inr=inr_limits[1],
            max_daily_loss_limit_inr=inr_limits[2],
            max_open_orders=body.max_open_orders,
            max_inflight_signals=body.max_inflight_signals,
        )
        _require_entry_policy(candidate_policy, stage="save", reduce_only=False)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or account.mode != "LIVE" or account.environment != "prod":
                raise HTTPException(status_code=404, detail="account_not_found")
            catalogue = await session.scalar(
                select(CatalogueSnapshot)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                    CatalogueSnapshot.fresh_until > now,
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            if catalogue is None:
                raise HTTPException(status_code=409, detail="catalogue_not_ready")
            if body.product_scope_mode == "ALL_SUPPORTED":
                catalogue_rows = list(
                    await session.scalars(
                        select(CatalogueProduct).where(CatalogueProduct.snapshot_id == catalogue.id)
                    )
                )
                product_ids = tuple(
                    sorted(
                        row.product_id
                        for row in catalogue_rows
                        if row.to_product().contract_type.value in ("perpetual_futures", "futures")
                        and row.to_product().notional_type.value == "vanilla"
                        and not row.to_product().is_quanto
                        and row.to_product().quoting_asset.symbol == "USD"
                        and row.to_product().contract_unit_currency
                        == row.to_product().underlying_asset.symbol
                        and row.to_product().state.value == "live"
                        and row.to_product().trading_status.value == "operational"
                        and not row.to_product().only_reduce_only_orders_allowed
                    )
                )
                if not product_ids:
                    raise HTTPException(status_code=409, detail="no_supported_futures")
            selected_products = list(
                await session.scalars(
                    select(CatalogueProduct).where(
                        CatalogueProduct.snapshot_id == catalogue.id,
                        CatalogueProduct.product_id.in_(product_ids),
                    )
                )
            )
            if {row.product_id for row in selected_products} != set(product_ids):
                raise HTTPException(status_code=400, detail="invalid_product_scope")
            products = [row.to_product() for row in selected_products]
            if any(
                product.contract_type.value not in ("perpetual_futures", "futures")
                or product.notional_type.value != "vanilla"
                or product.is_quanto
                or product.quoting_asset.symbol != "USD"
                or product.contract_unit_currency != product.underlying_asset.symbol
                or product.state.value != "live"
                or product.trading_status.value != "operational"
                or product.only_reduce_only_orders_allowed
                for product in products
            ):
                raise HTTPException(status_code=409, detail="symbol_not_allowed")
            row = await session.scalar(
                select(AccountRiskPolicy)
                .where(AccountRiskPolicy.account_id == account_id)
                .with_for_update()
            )
            policy_changed = row is None
            if row is None:
                row = AccountRiskPolicy(
                    id=uuid4(),
                    **_account_scope(account),
                    max_order_notional=limits[0],
                    max_position_notional=limits[1],
                    max_daily_loss=limits[2],
                    max_open_orders=body.max_open_orders,
                    max_inflight_signals=body.max_inflight_signals,
                    limit_currency="INR",
                    usd_inr_rate=usd_inr_rate,
                    max_order_limit_inr=inr_limits[0],
                    max_position_limit_inr=inr_limits[1],
                    max_daily_loss_limit_inr=inr_limits[2],
                    allowed_product_ids=json.dumps(product_ids),
                    product_scope_mode=body.product_scope_mode,
                    enabled=body.enabled,
                    auto_activation_enabled=body.auto_activation_enabled,
                    updated_by_user_id=actor.profile_id,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                current_product_ids = tuple(sorted(set(json.loads(row.allowed_product_ids))))
                policy_changed = (
                    row.max_order_notional != limits[0]
                    or row.max_position_notional != limits[1]
                    or row.max_daily_loss != limits[2]
                    or row.max_open_orders != body.max_open_orders
                    or row.max_inflight_signals != body.max_inflight_signals
                    or row.limit_currency != "INR"
                    or row.usd_inr_rate != usd_inr_rate
                    or row.max_order_limit_inr != inr_limits[0]
                    or row.max_position_limit_inr != inr_limits[1]
                    or row.max_daily_loss_limit_inr != inr_limits[2]
                    or current_product_ids != product_ids
                    or row.product_scope_mode != body.product_scope_mode
                    or row.enabled != body.enabled
                    or row.auto_activation_enabled != body.auto_activation_enabled
                )
                row.max_order_notional, row.max_position_notional, row.max_daily_loss = limits
                row.max_open_orders = body.max_open_orders
                row.max_inflight_signals = body.max_inflight_signals
                row.limit_currency = "INR"
                row.usd_inr_rate = usd_inr_rate
                (
                    row.max_order_limit_inr,
                    row.max_position_limit_inr,
                    row.max_daily_loss_limit_inr,
                ) = inr_limits
                row.allowed_product_ids = json.dumps(product_ids)
                row.product_scope_mode = body.product_scope_mode
                row.enabled = body.enabled
                row.auto_activation_enabled = body.auto_activation_enabled
                row.updated_by_user_id = actor.profile_id
                row.updated_at = now
                if policy_changed:
                    row.version += 1
            await append_audit(
                session,
                actor=actor,
                action="RISK_POLICY_UPDATED",
                target_type="account",
                target_id=str(account_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={
                    "enabled": body.enabled,
                    "mode": "ENFORCED" if body.enabled else "OWNER_OVERRIDE",
                    "productScopeMode": body.product_scope_mode,
                    "autoActivationEnabled": body.auto_activation_enabled,
                    "productCount": len(product_ids),
                    "policyVersion": row.version,
                    "qualificationReset": False,
                    "gatesPreserved": True,
                },
            )
        return {
            "accountId": str(account_id),
            "configured": True,
            "enabled": body.enabled,
            "mode": "ENFORCED" if body.enabled else "OWNER_OVERRIDE",
            "productScopeMode": body.product_scope_mode,
            "autoActivationEnabled": body.auto_activation_enabled,
            "policyVersion": row.version,
            "qualificationReset": False,
        }

    @app.put("/api/v1/admin/live-control")
    async def set_global_live_control(
        body: GlobalEntryGateBody, request: Request
    ) -> dict[str, object]:
        if body.entries_enabled:
            require_trading_writes_allowed()
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        now = datetime.now(UTC)
        async with database.transaction() as session:
            row = await session.get(PlatformLiveControl, "global", with_for_update=True)
            if row is None:
                raise HTTPException(status_code=503, detail="live_control_unavailable")
            row.entries_enabled = body.entries_enabled
            row.emergency_disabled = not body.entries_enabled
            row.reason = body.reason
            row.updated_by_user_id = actor.profile_id
            row.updated_at = now
            if not body.entries_enabled:
                controls = (
                    await session.execute(select(AccountLiveControl).with_for_update())
                ).scalars()
                for control in controls:
                    control.entries_enabled = False
                    control.emergency_disabled = True
                    control.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="GLOBAL_ENTRY_GATE_CHANGED",
                target_type="platform",
                target_id="global",
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"enabled": body.entries_enabled, "reason": body.reason},
            )
        return {"entriesEnabled": body.entries_enabled, "reason": body.reason}

    @app.put("/api/v1/admin/accounts/{account_id}/live-control")
    async def set_account_live_control(
        account_id: UUID, body: LiveGateBody, request: Request
    ) -> dict[str, object]:
        if body.entries_enabled or body.exits_enabled:
            require_trading_writes_allowed()
        actor = await admin(request, mutation=True)
        request_id = _request_id(request)
        now = datetime.now(UTC)
        if actor.last_login_at is None or now - actor.last_login_at > timedelta(minutes=15):
            raise HTTPException(status_code=403, detail="fresh_authentication_required")
        async with database.transaction() as session:
            control = await session.scalar(
                select(AccountLiveControl)
                .where(AccountLiveControl.account_id == account_id)
                .with_for_update()
            )
            if control is None:
                raise HTTPException(status_code=404, detail="account_not_found")
            if body.exits_enabled:
                failure = await live_gate_prerequisite(
                    session, account_id=account_id, now=now, for_entry=False
                )
                if failure is not None:
                    raise HTTPException(status_code=409, detail=failure)
            if body.entries_enabled:
                failure = await live_gate_prerequisite(
                    session, account_id=account_id, now=now, for_entry=True
                )
                if failure is not None:
                    raise HTTPException(status_code=409, detail=failure)
            control.entries_enabled = body.entries_enabled
            control.exits_enabled = body.exits_enabled
            control.emergency_disabled = not body.entries_enabled
            control.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="ACCOUNT_LIVE_GATE_CHANGED",
                target_type="account",
                target_id=str(account_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={
                    "entriesEnabled": body.entries_enabled,
                    "exitsEnabled": body.exits_enabled,
                    "reason": body.reason,
                },
            )
        return {
            "accountId": str(account_id),
            "entriesEnabled": body.entries_enabled,
            "exitsEnabled": body.exits_enabled,
        }

    @app.post("/api/v1/admin/accounts/{account_id}/force-open-gates")
    async def force_open_gates(account_id: UUID, request: Request) -> dict[str, object]:
        # Account and global gates must be staged through their separate endpoints.
        # Retain a fixed denial for older clients without preserving a combined-open path.
        raise HTTPException(status_code=409, detail="staged_activation_required")

    @app.get("/api/v1/admin/health/platform")
    async def platform_health(request: Request) -> dict[str, object]:
        await admin(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            global_control = await session.get(PlatformLiveControl, "global")
            rows = await session.execute(
                select(Account, AccountLiveControl, AccountRiskPolicy, PrivateWorkerLease)
                .join(AccountLiveControl, AccountLiveControl.account_id == Account.id)
                .outerjoin(AccountRiskPolicy, AccountRiskPolicy.account_id == Account.id)
                .outerjoin(PrivateWorkerLease, PrivateWorkerLease.account_id == Account.id)
                .where(Account.archived_at.is_(None))
                .order_by(Account.profile_name)
            )
            accounts = []
            for account, control, risk, lease in rows:
                reconciliation_age = (
                    None
                    if control.reconciled_at is None
                    else max(0, int((now - control.reconciled_at).total_seconds()))
                )
                accounts.append(
                    {
                        "accountId": str(account.id),
                        "profileName": account.profile_name,
                        "credentialState": control.credential_state,
                        "reconciliationState": control.reconciliation_state,
                        "reconciliationAgeSeconds": reconciliation_age,
                        "workerLeaseActive": lease is not None and lease.lease_until > now,
                        "workerGeneration": None if lease is None else lease.generation,
                        "riskConfigured": risk is not None,
                        **risk_health(risk),
                        "riskEnabled": bool(risk and risk.enabled),
                        "riskMode": (
                            "MISSING"
                            if risk is None
                            else "ENFORCED"
                            if risk.enabled
                            else "OWNER_OVERRIDE"
                        ),
                        "entriesEnabled": control.entries_enabled,
                        "exitsEnabled": control.exits_enabled,
                        "lastErrorCode": control.last_error_code,
                    }
                )
            return {
                "observedAt": _utc(now),
                "globalEntriesEnabled": bool(global_control and global_control.entries_enabled),
                "globalReason": None if global_control is None else global_control.reason,
                "accounts": accounts,
            }

    @app.get("/api/v1/admin/accounts/{account_id}/qualification")
    async def account_qualification(account_id: UUID, request: Request) -> dict[str, object]:
        await admin(request)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            account = await session.get(Account, account_id)
            if account is None or account.archived_at is not None:
                raise HTTPException(status_code=404, detail="account_not_found")
            ready, reason, evidence, streams = await qualification_status(
                session,
                account_id=account_id,
                now=now,
            )
            by_channel = {row.channel: row for row in streams}
            return {
                "accountId": str(account_id),
                "qualified": ready,
                "reason": reason,
                "observedAt": _utc(now),
                "requiredWindowHours": LIVE_QUALIFICATION_WINDOW_HOURS,
                "evidence": None
                if evidence is None
                else {
                    "releaseCommit": evidence.release_commit,
                    "evidenceSha256": evidence.evidence_sha256,
                    "status": evidence.status,
                    "windowStartedAt": _utc(evidence.window_started_at),
                    "windowCompletedAt": None
                    if evidence.window_completed_at is None
                    else _utc(evidence.window_completed_at),
                    "approvedAt": None
                    if evidence.approved_at is None
                    else _utc(evidence.approved_at),
                },
                "privateChannels": [
                    {
                        "channel": channel,
                        "state": "missing"
                        if channel not in by_channel
                        else by_channel[channel].state,
                        "sequence": None
                        if channel not in by_channel
                        else by_channel[channel].sequence_number,
                        "observedAt": None
                        if channel not in by_channel
                        else _utc(by_channel[channel].observed_at),
                    }
                    for channel in ("orders", "positions", "margins", "v2/user_trades")
                ],
            }

    @app.get("/api/v1/admin/audit")
    async def audit_log(request: Request) -> dict[str, object]:
        await admin(request)
        async with database.transaction() as session:
            rows = (
                await session.execute(
                    select(PlatformAuditEvent)
                    .order_by(desc(PlatformAuditEvent.occurred_at))
                    .limit(200)
                )
            ).scalars()
            return {
                "events": [
                    {
                        "id": str(row.id),
                        "action": row.action,
                        "targetType": row.target_type,
                        "targetId": row.target_id,
                        "outcome": row.outcome,
                        "occurredAt": _utc(row.occurred_at),
                    }
                    for row in rows
                ]
            }

    @app.get("/api/v1/gtt")
    async def list_gtt(request: Request, account_id: UUID) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            rows = (
                await session.execute(
                    select(GttOrder)
                    .where(GttOrder.account_id == account_id)
                    .order_by(desc(GttOrder.created_at))
                    .limit(500)
                )
            ).scalars()
            return {
                "orders": [
                    {
                        "id": str(row.id),
                        "accountId": str(row.account_id),
                        "productId": row.product_id,
                        "symbol": row.symbol,
                        "side": row.side,
                        "contracts": row.contracts,
                        "triggerKind": row.trigger_kind,
                        "protectionGroupId": None
                        if row.protection_group_id is None
                        else str(row.protection_group_id),
                        "triggerPrice": row.trigger_price,
                        "trailOffset": row.trail_offset,
                        "limitPrice": row.limit_price,
                        "reduceOnly": row.reduce_only,
                        "status": row.status,
                        "createdAt": _utc(row.created_at),
                        "updatedAt": _utc(row.updated_at),
                    }
                    for row in rows
                ]
            }

    @app.get("/api/v1/tradingview/configurations")
    async def list_tradingview_configurations(request: Request) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            configurations = list(
                (
                    await session.execute(
                        select(TradingViewConfiguration)
                        .where(TradingViewConfiguration.created_by_user_id == actor.profile_id)
                        .order_by(desc(TradingViewConfiguration.created_at))
                    )
                ).scalars()
            )
            config_ids = [row.id for row in configurations]
            links = (
                []
                if not config_ids
                else list(
                    (
                        await session.execute(
                            select(TradingViewConfigurationAccount).where(
                                TradingViewConfigurationAccount.configuration_id.in_(config_ids)
                            )
                        )
                    ).scalars()
                )
            )
            keys = (
                []
                if not config_ids
                else list(
                    (
                        await session.execute(
                            select(TradingViewWebhookKey).where(
                                TradingViewWebhookKey.configuration_id.in_(config_ids),
                                TradingViewWebhookKey.revoked_at.is_(None),
                            )
                        )
                    ).scalars()
                )
            )
            accounts_by_config: dict[UUID, list[str]] = {}
            for link in links:
                accounts_by_config.setdefault(link.configuration_id, []).append(
                    str(link.account_id)
                )
            fingerprints = {row.configuration_id: row.key_fingerprint for row in keys}
            return {
                "configurations": [
                    {
                        "id": str(row.id),
                        "name": row.name,
                        "enabled": row.enabled,
                        "accountIds": accounts_by_config.get(row.id, []),
                        "webhookConfigured": row.id in fingerprints,
                        "webhookFingerprint": fingerprints.get(row.id),
                        "updatedAt": _utc(row.updated_at),
                    }
                    for row in configurations
                ]
            }

    @app.post("/api/v1/tradingview/configurations")
    async def create_tradingview_configuration(
        body: TradingViewConfigurationBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        now, configuration_id = datetime.now(UTC), uuid4()
        account_ids = list(dict.fromkeys(body.account_ids))
        async with database.transaction() as session:
            accounts: dict[UUID, Account] = {}
            for account_id in account_ids:
                permission = await account_permission(session, actor, account_id)
                if actor.role == "viewer" or permission == "view":
                    raise HTTPException(status_code=403, detail="trading_permission_required")
                account = await session.get(Account, account_id)
                if account is None:
                    raise HTTPException(status_code=404, detail="account_not_found")
                accounts[account_id] = account
            session.add(
                TradingViewConfiguration(
                    id=configuration_id,
                    created_by_user_id=actor.profile_id,
                    name=body.name.strip(),
                    enabled=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            for account_id in account_ids:
                session.add(
                    TradingViewConfigurationAccount(
                        id=uuid4(),
                        configuration_id=configuration_id,
                        **_account_scope(accounts[account_id]),
                        created_at=now,
                    )
                )
        return {"id": str(configuration_id), "enabled": True}

    @app.patch("/api/v1/tradingview/configurations/{configuration_id}")
    async def update_tradingview_configuration(
        configuration_id: UUID,
        body: TradingViewConfigurationStateBody,
        request: Request,
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        async with database.transaction() as session:
            configuration = await session.get(TradingViewConfiguration, configuration_id)
            if configuration is None or configuration.created_by_user_id != actor.profile_id:
                raise HTTPException(status_code=404, detail="configuration_not_found")
            if body.account_ids is not None:
                account_ids = list(dict.fromkeys(body.account_ids))
                accounts: dict[UUID, Account] = {}
                for account_id in account_ids:
                    permission = await account_permission(session, actor, account_id)
                    if actor.role == "viewer" or permission == "view":
                        raise HTTPException(status_code=403, detail="trading_permission_required")
                    account = await session.get(Account, account_id)
                    if account is None:
                        raise HTTPException(status_code=404, detail="account_not_found")
                    accounts[account_id] = account
                await session.execute(
                    sql_delete(TradingViewConfigurationAccount).where(
                        TradingViewConfigurationAccount.configuration_id == configuration_id
                    )
                )
                now = datetime.now(UTC)
                for account_id in account_ids:
                    session.add(
                        TradingViewConfigurationAccount(
                            id=uuid4(),
                            configuration_id=configuration_id,
                            **_account_scope(accounts[account_id]),
                            created_at=now,
                        )
                    )
            if body.name is not None:
                configuration.name = body.name.strip()
            if body.enabled is not None:
                configuration.enabled = body.enabled
            configuration.updated_at = datetime.now(UTC)
        return {"id": str(configuration_id), "enabled": configuration.enabled}

    @app.post("/api/v1/tradingview/configurations/{configuration_id}/webhook-key")
    async def rotate_tradingview_configuration_key(
        configuration_id: UUID, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_session_required")
        raw_key = secrets.token_urlsafe(32)
        digest, now = hashlib.sha256(raw_key.encode("ascii")).hexdigest(), datetime.now(UTC)
        async with database.transaction() as session:
            configuration = await session.get(TradingViewConfiguration, configuration_id)
            if configuration is None or configuration.created_by_user_id != actor.profile_id:
                raise HTTPException(status_code=404, detail="configuration_not_found")
            active = list(
                (
                    await session.execute(
                        select(TradingViewWebhookKey).where(
                            TradingViewWebhookKey.configuration_id == configuration_id,
                            TradingViewWebhookKey.revoked_at.is_(None),
                        )
                    )
                ).scalars()
            )
            for row in active:
                row.revoked_at = now
            session.add(
                TradingViewWebhookKey(
                    id=uuid4(),
                    strategy_id=None,
                    configuration_id=configuration_id,
                    key_sha256=digest,
                    key_fingerprint=digest[:12],
                    created_by_user_id=actor.profile_id,
                    created_at=now,
                    revoked_at=None,
                )
            )
        return {"webhookKey": raw_key, "fingerprint": digest[:12], "shownOnce": True}

    @app.get("/api/v1/strategies")
    async def list_strategies(request: Request, account_id: UUID) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            rows = list(
                (
                    await session.execute(
                        select(TradingViewStrategy)
                        .where(TradingViewStrategy.account_id == account_id)
                        .order_by(desc(TradingViewStrategy.created_at))
                        .limit(500)
                    )
                ).scalars()
            )
            active_keys = {
                row.strategy_id: row.key_fingerprint
                for row in (
                    await session.execute(
                        select(TradingViewWebhookKey)
                        .join(
                            TradingViewStrategy,
                            TradingViewStrategy.id == TradingViewWebhookKey.strategy_id,
                        )
                        .where(
                            TradingViewStrategy.account_id == account_id,
                            TradingViewWebhookKey.revoked_at.is_(None),
                        )
                    )
                ).scalars()
            }
            return {
                "strategies": [
                    {
                        "id": str(row.id),
                        "accountId": str(row.account_id),
                        "name": row.name,
                        "productId": row.product_id,
                        "symbol": row.symbol,
                        "contracts": row.contracts,
                        "orderType": row.order_type,
                        "reduceOnly": row.reduce_only,
                        "stopLossPct": str(row.stop_loss_pct),
                        "targetPct": str(row.target_pct),
                        "trailingOffsetPct": str(row.trailing_offset_pct),
                        "protectionRequired": row.protection_required,
                        "enabled": row.enabled,
                        "version": row.version,
                        "webhookConfigured": row.id in active_keys,
                        "webhookFingerprint": active_keys.get(row.id),
                        "updatedAt": _utc(row.updated_at),
                    }
                    for row in rows
                ]
            }

    @app.get("/api/v1/contract-settings")
    async def list_contract_settings(
        request: Request, account_id: UUID | None = None
    ) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            if account_id is not None:
                await account_permission(session, actor, account_id)
            elif actor.role != "admin":
                raise HTTPException(status_code=403, detail="permission_denied")
            snapshot = await session.scalar(
                select(CatalogueSnapshot)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            products = (
                []
                if snapshot is None
                else list(
                    (
                        await session.execute(
                            select(CatalogueProduct)
                            .where(CatalogueProduct.snapshot_id == snapshot.id)
                            .order_by(CatalogueProduct.symbol)
                        )
                    ).scalars()
                )
            )
            setting_scope = (
                or_(
                    CryptoContractSetting.account_id.is_(None),
                    CryptoContractSetting.account_id == account_id,
                )
                if account_id is not None
                else CryptoContractSetting.account_id.is_(None)
            )
            saved = list(
                (
                    await session.execute(select(CryptoContractSetting).where(setting_scope))
                ).scalars()
            )
            global_rows = {row.product_id: row for row in saved if row.account_id is None}
            account_rows = {row.product_id: row for row in saved if row.account_id is not None}
            mapping_scope = (
                or_(
                    TradingViewSymbolMapping.account_id.is_(None),
                    TradingViewSymbolMapping.account_id == account_id,
                )
                if account_id is not None
                else TradingViewSymbolMapping.account_id.is_(None)
            )
            mappings = list(
                (
                    await session.execute(select(TradingViewSymbolMapping).where(mapping_scope))
                ).scalars()
            )
            global_mappings = {row.product_id: row for row in mappings if row.account_id is None}
            account_mappings = {
                row.product_id: row for row in mappings if row.account_id is not None
            }
            rows: list[dict[str, object]] = []
            for product in products:
                row = account_rows.get(product.product_id) or global_rows.get(product.product_id)
                mapping = account_mappings.get(product.product_id) or global_mappings.get(
                    product.product_id
                )
                explicit_mapping = (
                    mapping
                    if mapping is not None and mapping.tradingview_symbol != product.symbol
                    else None
                )
                rows.append(
                    {
                        "productId": product.product_id,
                        "symbol": product.symbol,
                        "atrMultiplier": str(row.atr_multiplier if row else Decimal("1.5")),
                        "atrPeriod": row.atr_period if row else 14,
                        "atrTimeframe": row.atr_timeframe if row else "1h",
                        "stopLossMultiplier": str(
                            row.stop_loss_multiplier if row else Decimal("1.2")
                        ),
                        "targetMultiplier": str(row.target_multiplier if row else Decimal("1.25")),
                        "lotMultiplier": row.lot_multiplier if row else 1,
                        "enabled": row.enabled if row else True,
                        "tradingviewSymbol": ""
                        if explicit_mapping is None
                        else explicit_mapping.tradingview_symbol,
                        "tradingviewMappingMode": "automatic"
                        if explicit_mapping is None
                        else "override",
                        "source": "account"
                        if product.product_id in account_rows
                        else "global"
                        if product.product_id in global_rows
                        else "default",
                    }
                )
            return {"settings": rows}

    @app.put("/api/v1/contract-settings")
    async def save_contract_settings(
        body: CryptoContractSettingsBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        if body.account_id is None and actor.role != "admin":
            raise HTTPException(status_code=403, detail="permission_denied")
        now = datetime.now(UTC)
        async with database.transaction() as session:
            account: Account | None = None
            if body.account_id is not None:
                permission = await account_permission(session, actor, body.account_id)
                if actor.role != "admin" and permission != "manage":
                    raise HTTPException(status_code=403, detail="permission_denied")
                account = await session.get(Account, body.account_id)
                if account is None:
                    raise HTTPException(status_code=404, detail="account_not_found")
            product_ids = {item.product_id for item in body.settings}
            snapshot_id = await session.scalar(
                select(CatalogueSnapshot.id)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            if snapshot_id is None:
                raise HTTPException(status_code=503, detail="catalogue_unavailable")
            catalogue_product_rows = (
                await session.execute(
                    select(CatalogueProduct.product_id, CatalogueProduct.symbol).where(
                        CatalogueProduct.snapshot_id == snapshot_id,
                        CatalogueProduct.product_id.in_(product_ids),
                    )
                )
            ).all()
            catalogue_products: dict[int, str] = {
                product_id: symbol for product_id, symbol in catalogue_product_rows
            }
            if set(catalogue_products) != product_ids:
                raise HTTPException(status_code=400, detail="unknown_contract_setting")
            changed = 0
            for item in body.settings:
                values = [item.atr_multiplier, item.stop_loss_multiplier, item.target_multiplier]
                try:
                    atr, stop, target = (Decimal(value) for value in values)
                except InvalidOperation:
                    raise HTTPException(
                        status_code=400, detail="invalid_contract_setting"
                    ) from None
                if any(not value.is_finite() or value <= 0 for value in (atr, stop, target)):
                    raise HTTPException(status_code=400, detail="invalid_contract_setting")
                row = await session.scalar(
                    select(CryptoContractSetting).where(
                        CryptoContractSetting.account_id.is_(None)
                        if body.account_id is None
                        else CryptoContractSetting.account_id == body.account_id,
                        CryptoContractSetting.product_id == item.product_id,
                    )
                )
                if row is None:
                    row = CryptoContractSetting(
                        id=uuid4(),
                        **_optional_account_scope(account),
                        product_id=item.product_id,
                        symbol=catalogue_products[item.product_id],
                        atr_multiplier=atr,
                        atr_period=item.atr_period,
                        atr_timeframe=item.atr_timeframe,
                        stop_loss_multiplier=stop,
                        target_multiplier=target,
                        lot_multiplier=item.lot_multiplier,
                        enabled=item.enabled,
                        updated_by_user_id=actor.profile_id,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                else:
                    row.symbol = catalogue_products[item.product_id]
                    row.atr_multiplier = atr
                    row.atr_period = item.atr_period
                    row.atr_timeframe = item.atr_timeframe
                    row.stop_loss_multiplier = stop
                    row.target_multiplier = target
                    row.lot_multiplier = item.lot_multiplier
                    row.enabled = item.enabled
                    row.updated_by_user_id = actor.profile_id
                    row.updated_at = now
                changed += 1
                mapping = await session.scalar(
                    select(TradingViewSymbolMapping).where(
                        TradingViewSymbolMapping.account_id.is_(None)
                        if body.account_id is None
                        else TradingViewSymbolMapping.account_id == body.account_id,
                        TradingViewSymbolMapping.product_id == item.product_id,
                    )
                )
                tv_symbol = (item.tradingview_symbol or "").strip().upper()
                if not tv_symbol:
                    if mapping is not None:
                        await session.delete(mapping)
                    continue
                if re.fullmatch(r"[A-Z0-9_.:-]+", tv_symbol) is None:
                    raise HTTPException(status_code=400, detail="invalid_tradingview_symbol")
                if mapping is None:
                    session.add(
                        TradingViewSymbolMapping(
                            id=uuid4(),
                            **_optional_account_scope(account),
                            tradingview_symbol=tv_symbol,
                            product_id=item.product_id,
                            delta_symbol=catalogue_products[item.product_id],
                            enabled=item.enabled,
                            updated_by_user_id=actor.profile_id,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                else:
                    mapping.tradingview_symbol = tv_symbol
                    mapping.delta_symbol = catalogue_products[item.product_id]
                    mapping.enabled = item.enabled
                    mapping.updated_by_user_id = actor.profile_id
                    mapping.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="CRYPTO_CONTRACT_SETTINGS_UPDATED",
                target_type="account" if body.account_id is not None else "platform",
                target_id=str(body.account_id) if body.account_id is not None else "global",
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"settingCount": changed},
            )
        return {"updated": changed}

    @app.get("/api/v1/strategies/signals")
    async def list_strategy_signals(request: Request, account_id: UUID) -> dict[str, object]:
        actor = await principal(request)
        async with database.transaction() as session:
            await account_permission(session, actor, account_id)
            rows = (
                await session.execute(
                    select(
                        TradingViewSignal,
                        TradingViewStrategy.name,
                        TradingViewStrategy.product_id,
                        TradingViewStrategy.symbol,
                    )
                    .join(
                        TradingViewStrategy,
                        TradingViewStrategy.id == TradingViewSignal.strategy_id,
                        isouter=True,
                    )
                    .where(TradingViewSignal.account_id == account_id)
                    .order_by(desc(TradingViewSignal.received_at))
                    .limit(500)
                )
            ).all()
            return {
                "signals": [
                    {
                        "id": str(signal.id),
                        "accountId": str(signal.account_id),
                        "strategyId": (
                            None if signal.strategy_id is None else str(signal.strategy_id)
                        ),
                        "strategyName": strategy_name or "Dynamic webhook",
                        "productId": signal.product_id or product_id,
                        "symbol": signal.symbol or symbol,
                        "externalSignalId": signal.external_signal_id,
                        "side": signal.side,
                        "limitPrice": signal.limit_price,
                        "status": signal.status,
                        "rejectionCode": signal.rejection_code,
                        "intentId": None if signal.intent_id is None else str(signal.intent_id),
                        "receivedAt": _utc(signal.received_at),
                        "processedAt": (
                            None if signal.processed_at is None else _utc(signal.processed_at)
                        ),
                    }
                    for signal, strategy_name, product_id, symbol in rows
                ]
            }

    @app.post("/api/v1/strategies")
    async def create_strategy(body: TradingViewStrategyBody, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        now, strategy_id = datetime.now(UTC), uuid4()
        protection_values = (
            _positive_decimal(body.stop_loss_pct),
            _positive_decimal(body.target_pct),
            _positive_decimal(body.trailing_offset_pct),
        )
        if any(value > 100 for value in protection_values):
            raise HTTPException(status_code=400, detail="invalid_protection")
        async with database.transaction() as session:
            permission = await account_permission(session, actor, body.account_id)
            if actor.role != "admin" and permission != "manage":
                raise HTTPException(status_code=403, detail="permission_denied")
            account = await session.get(Account, body.account_id)
            if account is None:
                raise HTTPException(status_code=404, detail="account_not_found")
            if not body.protection_required:
                raise HTTPException(status_code=409, detail="protection_required")
            product = await session.scalar(
                select(CatalogueProduct)
                .join(CatalogueSnapshot, CatalogueSnapshot.id == CatalogueProduct.snapshot_id)
                .where(
                    CatalogueSnapshot.region == "india",
                    CatalogueSnapshot.environment == "prod",
                    CatalogueSnapshot.fresh_until > now,
                    CatalogueProduct.product_id == body.product_id,
                    CatalogueProduct.symbol == body.symbol,
                )
                .order_by(desc(CatalogueSnapshot.validated_at))
                .limit(1)
            )
            if product is None:
                raise HTTPException(status_code=409, detail="strategy_product_not_ready")
            session.add(
                TradingViewStrategy(
                    id=strategy_id,
                    **_account_scope(account),
                    created_by_user_id=actor.profile_id,
                    name=body.name,
                    product_id=body.product_id,
                    symbol=body.symbol,
                    contracts=body.contracts,
                    order_type=body.order_type,
                    reduce_only=body.reduce_only,
                    stop_loss_pct=protection_values[0],
                    target_pct=protection_values[1],
                    trailing_offset_pct=protection_values[2],
                    protection_required=body.protection_required,
                    enabled=body.enabled,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="TRADINGVIEW_STRATEGY_CREATED",
                target_type="strategy",
                target_id=str(strategy_id),
                outcome="SUCCEEDED",
                request_id=request_id,
                details={"accountId": str(body.account_id), "enabled": body.enabled},
            )
        return {"id": str(strategy_id), "enabled": body.enabled}

    @app.patch("/api/v1/strategies/{strategy_id}")
    async def update_strategy_state(
        strategy_id: UUID, body: TradingViewStrategyStateBody, request: Request
    ) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        now = datetime.now(UTC)
        async with database.transaction() as session:
            strategy = await session.get(TradingViewStrategy, strategy_id)
            if strategy is None:
                raise HTTPException(status_code=404, detail="strategy_not_found")
            permission = await account_permission(session, actor, strategy.account_id)
            if actor.role != "admin" and permission != "manage":
                raise HTTPException(status_code=403, detail="permission_denied")
            if body.protection_required is False:
                raise HTTPException(status_code=409, detail="protection_required")
            if (body.product_id is None) != (body.symbol is None):
                raise HTTPException(status_code=400, detail="strategy_product_incomplete")
            if body.product_id is not None and body.symbol is not None:
                product = await session.scalar(
                    select(CatalogueProduct)
                    .join(CatalogueSnapshot, CatalogueSnapshot.id == CatalogueProduct.snapshot_id)
                    .where(
                        CatalogueSnapshot.region == "india",
                        CatalogueSnapshot.environment == "prod",
                        CatalogueSnapshot.fresh_until > now,
                        CatalogueProduct.product_id == body.product_id,
                        CatalogueProduct.symbol == body.symbol,
                    )
                    .order_by(desc(CatalogueSnapshot.validated_at))
                    .limit(1)
                )
                if product is None:
                    raise HTTPException(status_code=409, detail="strategy_product_not_ready")
                strategy.product_id = body.product_id
                strategy.symbol = body.symbol
            for field in (
                "name",
                "contracts",
                "order_type",
                "reduce_only",
                "enabled",
                "protection_required",
            ):
                value = getattr(body, field)
                if value is not None:
                    setattr(strategy, field, value)
            for field in ("stop_loss_pct", "target_pct", "trailing_offset_pct"):
                value = getattr(body, field)
                if value is not None:
                    parsed = _positive_decimal(value)
                    if parsed > 100:
                        raise HTTPException(status_code=400, detail="invalid_protection")
                    setattr(strategy, field, parsed)
            strategy.version += 1
            strategy.updated_at = now
            await append_audit(
                session,
                actor=actor,
                action="TRADINGVIEW_STRATEGY_UPDATED",
                target_type="strategy",
                target_id=str(strategy.id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
            )
        return {"id": str(strategy_id), "enabled": strategy.enabled}

    @app.post("/api/v1/strategies/{strategy_id}/webhook-key")
    async def rotate_strategy_key(strategy_id: UUID, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_session_required")
        raw_key = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw_key.encode("ascii")).hexdigest()
        now = datetime.now(UTC)
        async with database.transaction() as session:
            strategy = await session.get(TradingViewStrategy, strategy_id)
            if strategy is None:
                raise HTTPException(status_code=404, detail="strategy_not_found")
            permission = await account_permission(session, actor, strategy.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            active = (
                await session.execute(
                    select(TradingViewWebhookKey).where(
                        TradingViewWebhookKey.strategy_id == strategy_id,
                        TradingViewWebhookKey.revoked_at.is_(None),
                    )
                )
            ).scalars()
            for row in active:
                row.revoked_at = now
            session.add(
                TradingViewWebhookKey(
                    id=uuid4(),
                    strategy_id=strategy_id,
                    key_sha256=digest,
                    key_fingerprint=digest[:12],
                    created_by_user_id=actor.profile_id,
                    created_at=now,
                    revoked_at=None,
                )
            )
            await append_audit(
                session,
                actor=actor,
                action="TRADINGVIEW_KEY_ROTATED",
                target_type="strategy",
                target_id=str(strategy_id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={"fingerprint": digest[:12]},
            )
        return {
            "webhookPath": f"/api/v1/webhooks/tradingview/{raw_key}",
            "fingerprint": digest[:12],
            "shownOnce": True,
        }

    @app.delete("/api/v1/strategies/{strategy_id}/webhook-key")
    async def revoke_strategy_key(strategy_id: UUID, request: Request) -> dict[str, object]:
        actor = await principal(request, mutation=True)
        if actor.last_login_at is None or datetime.now(UTC) - actor.last_login_at > timedelta(
            minutes=15
        ):
            raise HTTPException(status_code=403, detail="fresh_session_required")
        now = datetime.now(UTC)
        async with database.transaction() as session:
            strategy = await session.get(TradingViewStrategy, strategy_id)
            if strategy is None:
                raise HTTPException(status_code=404, detail="strategy_not_found")
            permission = await account_permission(session, actor, strategy.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            active = list(
                (
                    await session.execute(
                        select(TradingViewWebhookKey).where(
                            TradingViewWebhookKey.strategy_id == strategy_id,
                            TradingViewWebhookKey.revoked_at.is_(None),
                        )
                    )
                ).scalars()
            )
            for row in active:
                row.revoked_at = now
            await append_audit(
                session,
                actor=actor,
                action="TRADINGVIEW_KEY_REVOKED",
                target_type="strategy",
                target_id=str(strategy.id),
                outcome="SUCCEEDED",
                request_id=_request_id(request),
                details={"revokedCount": len(active)},
            )
        return {"id": str(strategy_id), "revoked": len(active)}

    @app.post("/api/v1/webhooks/tradingview/{key}")
    async def tradingview_webhook(key: str, body: TradingViewWireBody) -> JSONResponse:
        body = _normalize_tradingview_body(body)
        require_trading_writes_allowed()
        signal_id = body.signal_id
        timestamp = body.timestamp
        if signal_id is None:
            raise HTTPException(status_code=400, detail="invalid_signal_id")
        if timestamp is None:
            raise HTTPException(status_code=400, detail="invalid_signal_timestamp")
        if len(key) < 32 or len(key) > 128 or re.fullmatch(r"[A-Za-z0-9_-]+", key) is None:
            raise HTTPException(status_code=404, detail="webhook_not_found")
        if body.webhook_key is not None and not hmac.compare_digest(body.webhook_key, key):
            raise HTTPException(status_code=404, detail="webhook_not_found")
        now = datetime.now(UTC)
        try:
            signal_time = (
                datetime.fromtimestamp(timestamp, tz=UTC)
                if isinstance(timestamp, int)
                else datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            )
            if signal_time.tzinfo is None:
                raise ValueError
            signal_time = signal_time.astimezone(UTC)
        except (OSError, OverflowError, ValueError):
            raise HTTPException(status_code=400, detail="invalid_signal_timestamp") from None
        if abs((now - signal_time).total_seconds()) > 60:
            raise HTTPException(status_code=409, detail="stale_signal")
        if re.fullmatch(r"[A-Za-z0-9_.:-]+", signal_id) is None:
            raise HTTPException(status_code=400, detail="invalid_signal_id")
        action = body.action or body.side
        if action is None:
            raise HTTPException(status_code=400, detail="signal_action_required")
        execution_side = (
            "sell" if action == "exit_long" else "buy" if action == "exit_short" else action
        )
        reduce_only = action in {"exit_long", "exit_short"}
        normalized_symbol = None if body.symbol is None else body.symbol.strip().upper()
        if normalized_symbol is None or re.fullmatch(r"[A-Z0-9_.:-]+", normalized_symbol) is None:
            raise HTTPException(status_code=400, detail="invalid_signal_symbol")
        if body.limit_price is not None:
            try:
                limit = Decimal(body.limit_price)
            except InvalidOperation:
                raise HTTPException(status_code=400, detail="invalid_limit_price") from None
            if not limit.is_finite() or limit <= 0:
                raise HTTPException(status_code=400, detail="invalid_limit_price")
        atr_value: Decimal | None = None
        if body.atr is not None:
            try:
                atr_value = Decimal(body.atr)
            except InvalidOperation:
                raise HTTPException(status_code=400, detail="invalid_atr") from None
            if not atr_value.is_finite() or atr_value <= 0:
                raise HTTPException(status_code=400, detail="invalid_atr")
        digest = hashlib.sha256(key.encode("ascii")).hexdigest()
        payload_digest = hashlib.sha256(
            json.dumps(
                {
                    "limitPrice": body.limit_price,
                    "action": action,
                    "atr": body.atr,
                    "contracts": body.contracts,
                    "side": execution_side,
                    "signalId": signal_id,
                    "symbol": body.symbol,
                    "timestamp": timestamp,
                },
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("ascii")
        ).hexdigest()
        account_ids_to_wake: list[UUID] = []
        async with database.transaction() as session:
            webhook_key = await session.scalar(
                select(TradingViewWebhookKey).where(
                    TradingViewWebhookKey.key_sha256 == digest,
                    TradingViewWebhookKey.revoked_at.is_(None),
                )
            )
            if webhook_key is not None and webhook_key.configuration_id is not None:
                configuration = await session.get(
                    TradingViewConfiguration, webhook_key.configuration_id
                )
                if configuration is None or not configuration.enabled:
                    raise HTTPException(status_code=404, detail="webhook_not_found")
                links = list(
                    (
                        await session.execute(
                            select(TradingViewConfigurationAccount).where(
                                TradingViewConfigurationAccount.configuration_id == configuration.id
                            )
                        )
                    ).scalars()
                )
                if not links:
                    raise HTTPException(status_code=409, detail="webhook_has_no_accounts")
                accepted: list[str] = []
                rejected: list[dict[str, str]] = []
                automatic_products: list[Product] | None = None
                for link in links:
                    mapping = await session.scalar(
                        select(TradingViewSymbolMapping)
                        .where(
                            TradingViewSymbolMapping.tradingview_symbol == normalized_symbol,
                            TradingViewSymbolMapping.enabled.is_(True),
                            or_(
                                TradingViewSymbolMapping.account_id == link.account_id,
                                TradingViewSymbolMapping.account_id.is_(None),
                            ),
                        )
                        .order_by(desc(TradingViewSymbolMapping.account_id.is_not(None)))
                        .limit(1)
                    )
                    resolved_product_id: int
                    resolved_delta_symbol: str
                    if mapping is not None:
                        resolved_product_id = mapping.product_id
                        resolved_delta_symbol = mapping.delta_symbol
                    else:
                        if automatic_products is None:
                            snapshot = await session.scalar(
                                select(CatalogueSnapshot)
                                .where(
                                    CatalogueSnapshot.region == "india",
                                    CatalogueSnapshot.environment == "prod",
                                    CatalogueSnapshot.fresh_until > now,
                                )
                                .order_by(desc(CatalogueSnapshot.validated_at))
                                .limit(1)
                            )
                            catalogue_rows = (
                                []
                                if snapshot is None
                                else list(
                                    await session.scalars(
                                        select(CatalogueProduct).where(
                                            CatalogueProduct.snapshot_id == snapshot.id
                                        )
                                    )
                                )
                            )
                            automatic_products = [row.to_product() for row in catalogue_rows]
                        automatic_symbol = normalized_symbol
                        if not automatic_symbol.endswith(".P"):
                            automatic_symbol = f"{automatic_symbol}.P"
                        resolution = resolve_tradingview_perpetual(
                            automatic_symbol, automatic_products
                        )
                        if resolution.product is None:
                            rejected.append(
                                {
                                    "accountId": str(link.account_id),
                                    "reason": resolution.rejection_reason
                                    or "automatic_symbol_not_found",
                                }
                            )
                            continue
                        resolved_product_id = resolution.product.id
                        resolved_delta_symbol = resolution.product.symbol
                    setting = await session.scalar(
                        select(CryptoContractSetting)
                        .where(
                            CryptoContractSetting.product_id == resolved_product_id,
                            or_(
                                CryptoContractSetting.account_id == link.account_id,
                                CryptoContractSetting.account_id.is_(None),
                            ),
                        )
                        .order_by(desc(CryptoContractSetting.account_id.is_not(None)))
                        .limit(1)
                    )
                    if setting is None or not setting.enabled:
                        rejected.append(
                            {
                                "accountId": str(link.account_id),
                                "reason": "contract_setting_disabled",
                            }
                        )
                        continue
                    qualified, reason, _, _ = await qualification_status(
                        session, account_id=link.account_id, now=now
                    )
                    if not qualified:
                        rejected.append({"accountId": str(link.account_id), "reason": reason})
                        continue
                    risk = await session.scalar(
                        select(AccountRiskPolicy).where(
                            AccountRiskPolicy.account_id == link.account_id
                        )
                    )
                    inflight = await session.scalar(
                        select(func.count(TradingViewSignal.id)).where(
                            TradingViewSignal.account_id == link.account_id,
                            TradingViewSignal.status.in_(("received", "admitted")),
                        )
                    )
                    risk_reason = policy_rejection(risk, stage="receipt", reduce_only=reduce_only)
                    if risk_reason:
                        rejected.append({"accountId": str(link.account_id), "reason": risk_reason})
                        continue
                    if (
                        not reduce_only
                        and risk is not None
                        and int(inflight or 0) >= risk.max_inflight_signals
                    ):
                        rejected.append(
                            {
                                "accountId": str(link.account_id),
                                "reason": "signal_concurrency_exceeded",
                            }
                        )
                        continue
                    existing = await session.scalar(
                        select(TradingViewSignal).where(
                            TradingViewSignal.configuration_id == configuration.id,
                            TradingViewSignal.account_id == link.account_id,
                            TradingViewSignal.external_signal_id == signal_id,
                        )
                    )
                    if existing is not None:
                        if existing.payload_sha256 != payload_digest:
                            rejected.append(
                                {"accountId": str(link.account_id), "reason": "signal_id_conflict"}
                            )
                        else:
                            accepted.append(str(link.account_id))
                        continue
                    session.add(
                        TradingViewSignal(
                            id=uuid4(),
                            strategy_id=None,
                            configuration_id=configuration.id,
                            account_id=link.account_id,
                            region=link.region,
                            environment=link.environment,
                            mode=link.mode,
                            external_signal_id=signal_id,
                            side=execution_side,
                            product_id=resolved_product_id,
                            symbol=resolved_delta_symbol,
                            contracts=body.contracts * setting.lot_multiplier,
                            order_type="market",
                            reduce_only=reduce_only,
                            created_by_user_id=configuration.created_by_user_id,
                            atr_value=atr_value,
                            atr_multiplier=setting.atr_multiplier,
                            stop_loss_multiplier=setting.stop_loss_multiplier,
                            target_multiplier=setting.target_multiplier,
                            limit_price=None,
                            payload_sha256=payload_digest,
                            status="received",
                            rejection_code=None,
                            intent_id=None,
                            received_at=now,
                            processed_at=None,
                        )
                    )
                    accepted.append(str(link.account_id))
                    account_ids_to_wake.append(link.account_id)
                for rejection in rejected:
                    rejected_account_id = UUID(rejection["accountId"])
                    existing = await session.scalar(
                        select(TradingViewSignal).where(
                            TradingViewSignal.configuration_id == configuration.id,
                            TradingViewSignal.account_id == rejected_account_id,
                            TradingViewSignal.external_signal_id == signal_id,
                        )
                    )
                    if existing is not None:
                        continue
                    rejected_link = next(
                        link for link in links if link.account_id == rejected_account_id
                    )
                    session.add(
                        TradingViewSignal(
                            id=uuid4(),
                            strategy_id=None,
                            configuration_id=configuration.id,
                            account_id=rejected_link.account_id,
                            region=rejected_link.region,
                            environment=rejected_link.environment,
                            mode=rejected_link.mode,
                            external_signal_id=signal_id,
                            side=execution_side,
                            product_id=None,
                            symbol=normalized_symbol,
                            contracts=body.contracts,
                            order_type="market",
                            reduce_only=reduce_only,
                            created_by_user_id=configuration.created_by_user_id,
                            atr_value=atr_value,
                            limit_price=None,
                            payload_sha256=payload_digest,
                            status="rejected",
                            rejection_code=rejection["reason"],
                            intent_id=None,
                            received_at=now,
                            processed_at=now,
                        )
                    )
                if not accepted:
                    response_content = {
                        "status": "rejected",
                        "accounts": rejected,
                    }
                    response_status = 409
                else:
                    response_content = {
                        "status": "received",
                        "acceptedAccountIds": accepted,
                        "rejectedAccounts": rejected,
                    }
                    response_status = 202
                strategy = None
            else:
                response_content = {"status": "received"}
                response_status = 202
                strategy = (
                    None
                    if webhook_key is None or webhook_key.strategy_id is None
                    else await session.get(TradingViewStrategy, webhook_key.strategy_id)
                )
                if strategy is None:
                    raise HTTPException(status_code=404, detail="webhook_not_found")
            if strategy is not None:
                if not strategy.enabled:
                    raise HTTPException(status_code=404, detail="webhook_not_found")
                account_ids_to_wake.append(strategy.account_id)
                if normalized_symbol != strategy.symbol.upper():
                    raise HTTPException(status_code=409, detail="strategy_symbol_mismatch")
                if not strategy.protection_required:
                    raise HTTPException(status_code=409, detail="protection_required")
                qualified, reason, _, _ = await qualification_status(
                    session,
                    account_id=strategy.account_id,
                    now=now,
                )
                if not qualified:
                    raise HTTPException(status_code=409, detail=reason)
                risk = await session.scalar(
                    select(AccountRiskPolicy).where(
                        AccountRiskPolicy.account_id == strategy.account_id
                    )
                )
                inflight = await session.scalar(
                    select(func.count(TradingViewSignal.id)).where(
                        TradingViewSignal.account_id == strategy.account_id,
                        TradingViewSignal.status.in_(("received", "admitted")),
                    )
                )
                _require_entry_policy(risk, stage="receipt", reduce_only=strategy.reduce_only)
                if (
                    not strategy.reduce_only
                    and risk is not None
                    and int(inflight or 0) >= risk.max_inflight_signals
                ):
                    raise HTTPException(status_code=409, detail="signal_concurrency_exceeded")
                if (strategy.order_type == "limit") != (body.limit_price is not None):
                    raise HTTPException(status_code=409, detail="strategy_signal_incompatible")
                existing = await session.scalar(
                    select(TradingViewSignal).where(
                        TradingViewSignal.strategy_id == strategy.id,
                        TradingViewSignal.external_signal_id == signal_id,
                    )
                )
                if existing is not None:
                    if existing.payload_sha256 != payload_digest:
                        raise HTTPException(status_code=409, detail="signal_id_conflict")
                    response_content = {"status": "duplicate"}
                else:
                    session.add(
                        TradingViewSignal(
                            id=uuid4(),
                            strategy_id=strategy.id,
                            configuration_id=None,
                            account_id=strategy.account_id,
                            region=strategy.region,
                            environment=strategy.environment,
                            mode=strategy.mode,
                            external_signal_id=signal_id,
                            side=execution_side,
                            limit_price=body.limit_price,
                            payload_sha256=payload_digest,
                            status="received",
                            rejection_code=None,
                            intent_id=None,
                            received_at=now,
                            processed_at=None,
                        )
                    )
        for account_id in account_ids_to_wake:
            try:
                await publish_json(
                    ORDER_CHANNEL,
                    {"accountId": str(account_id), "reason": "tradingview_signal_received"},
                )
                await publish_json(
                    ACCOUNT_CHANNEL,
                    {"accountId": str(account_id), "reason": "tradingview_signal_received"},
                )
            except Exception:
                _LOGGER.warning("tradingview_wakeup_publish_failed", account_id=str(account_id))
        return JSONResponse(status_code=response_status, content=response_content)

    @app.post("/api/v1/webhooks/tradingview")
    async def stable_tradingview_webhook(body: TradingViewWireBody) -> JSONResponse:
        """Accept the preferred stable TradingView URL with the key in JSON."""
        body = _normalize_tradingview_body(body)
        if body.webhook_key is None:
            raise HTTPException(status_code=404, detail="webhook_not_found")
        return await tradingview_webhook(body.webhook_key, body)

    @app.post("/api/v1/gtt")
    async def create_gtt(body: GttBody, request: Request) -> dict[str, object]:
        require_manual_trading_allowed()
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        values = [
            value
            for value in (body.trigger_price, body.trail_offset, body.limit_price)
            if value is not None
        ]
        try:
            parsed = [Decimal(value) for value in values]
        except InvalidOperation:
            raise HTTPException(status_code=400, detail="invalid_price") from None
        if any(not value.is_finite() or value <= 0 for value in parsed):
            raise HTTPException(status_code=400, detail="invalid_price")
        if (body.trigger_kind == "trailing_stop") != (body.trail_offset is not None):
            raise HTTPException(status_code=400, detail="invalid_trigger")
        if body.trigger_kind != "trailing_stop" and body.trigger_price is None:
            raise HTTPException(status_code=400, detail="invalid_trigger")
        now, gtt_id = datetime.now(UTC), uuid4()
        try:
            async with database.transaction() as session:
                permission = await account_permission(session, actor, body.account_id)
                if actor.role == "viewer" or permission == "view":
                    raise HTTPException(status_code=403, detail="trading_permission_required")
                account = await session.get(Account, body.account_id)
                control = (
                    await session.execute(
                        select(AccountLiveControl).where(
                            AccountLiveControl.account_id == body.account_id
                        )
                    )
                ).scalar_one_or_none()
                lease = await session.scalar(
                    select(PrivateWorkerLease).where(
                        PrivateWorkerLease.account_id == body.account_id
                    )
                )
                snapshot = await session.scalar(
                    select(PrivateReconciliationSnapshot)
                    .where(PrivateReconciliationSnapshot.account_id == body.account_id)
                    .order_by(desc(PrivateReconciliationSnapshot.observed_at))
                    .limit(1)
                )
                quote = await session.scalar(
                    select(MarketQuote).where(
                        MarketQuote.region == "india",
                        MarketQuote.environment == "prod",
                        MarketQuote.product_id == body.product_id,
                        MarketQuote.observed_at >= now - timedelta(seconds=30),
                    )
                )
                if (
                    account is None
                    or account.mode != "LIVE"
                    or account.identity_verified_at is None
                    or account.current_credential_version is None
                    or control is None
                    or control.credential_state != "verified"
                    or control.reconciliation_state != "ready"
                    or control.reconciled_at is None
                    or control.reconciled_at < now - timedelta(seconds=60)
                    or not control.exits_enabled
                    or lease is None
                    or lease.lease_until <= now
                    or snapshot is None
                    or snapshot.outcome != "ready"
                    or snapshot.worker_owner_id != lease.owner_id
                    or snapshot.worker_generation != lease.generation
                    or snapshot.credential_version != lease.credential_version
                    or quote is None
                ):
                    raise HTTPException(status_code=409, detail="account_not_live_ready")
                row = GttOrder(
                    id=gtt_id,
                    **_account_scope(account),
                    created_by_user_id=actor.profile_id,
                    product_id=body.product_id,
                    symbol=body.symbol,
                    side=body.side,
                    contracts=body.contracts,
                    trigger_kind=body.trigger_kind,
                    trigger_price=body.trigger_price,
                    trail_offset=body.trail_offset,
                    limit_price=body.limit_price,
                    trail_anchor=None,
                    last_quote_id=None,
                    reduce_only=True,
                    status="armed",
                    idempotency_key=UUID(request_id),
                    triggered_order_id=None,
                    triggered_at=None,
                    trigger_evidence_sha256=None,
                    last_error_code=None,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
                await append_audit(
                    session,
                    actor=actor,
                    action="GTT_ARMED",
                    target_type="gtt",
                    target_id=str(gtt_id),
                    outcome="SUCCEEDED",
                    request_id=request_id,
                    details={"accountId": str(body.account_id), "triggerKind": body.trigger_kind},
                )
        except IntegrityError:
            async with database.transaction() as session:
                existing = (
                    await session.execute(
                        select(GttOrder).where(
                            GttOrder.account_id == body.account_id,
                            GttOrder.idempotency_key == UUID(request_id),
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    raise HTTPException(status_code=409, detail="gtt_conflict") from None
                gtt_id = existing.id
        return {"id": str(gtt_id), "status": "armed", "reduceOnly": True}

    @app.post("/api/v1/gtt/{gtt_id}/cancel")
    async def cancel_gtt(gtt_id: UUID, request: Request) -> dict[str, object]:
        require_trading_writes_allowed()
        actor = await principal(request, mutation=True)
        request_id = _request_id(request)
        async with database.transaction() as session:
            row = await session.get(GttOrder, gtt_id)
            if row is None:
                raise HTTPException(status_code=404, detail="gtt_not_found")
            permission = await account_permission(session, actor, row.account_id)
            if actor.role == "viewer" or permission == "view":
                raise HTTPException(status_code=403, detail="trading_permission_required")
            if row.status not in {"armed", "triggered"}:
                raise HTTPException(status_code=409, detail="gtt_not_cancellable")
            row.status, row.updated_at = "cancelled", datetime.now(UTC)
            await append_audit(
                session,
                actor=actor,
                action="GTT_CANCELLED",
                target_type="gtt",
                target_id=str(row.id),
                outcome="SUCCEEDED",
                request_id=request_id,
            )
        return {"id": str(gtt_id), "status": "cancelled"}

    return auth


__all__ = ["install_platform_routes"]
