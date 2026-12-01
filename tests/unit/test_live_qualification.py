import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from hmt_crypto.api.platform_api import RiskPolicyBody
from hmt_crypto.live_qualification_policy import (
    APPROVED_LIVE_RISK_SCOPE,
    LIVE_QUALIFICATION_MIN_MINUTES,
    LIVE_QUALIFICATION_WINDOW,
    LIVE_QUALIFICATION_WINDOW_HOURS,
    LIVE_RECONCILIATION_EVIDENCE_INTERVAL_SECONDS,
    LIVE_RECONCILIATION_MAX_GAP_SECONDS,
    _qualification_min_minutes,
    canonical_risk_policy_scope,
    qualification_window_is_complete,
    risk_scope_is_approved,
)
from hmt_crypto.qualification import _continuous

ROOT = Path(__file__).resolve().parents[2]


def test_live_qualification_window_defaults_to_fifteen_minutes() -> None:
    assert LIVE_QUALIFICATION_MIN_MINUTES == 15
    assert LIVE_QUALIFICATION_WINDOW_HOURS == 0.25
    assert LIVE_QUALIFICATION_WINDOW == timedelta(minutes=15)


def test_qualification_duration_cannot_be_lowered_below_fifteen_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("QUALIFICATION_MIN_MINUTES", "14")
    with pytest.raises(RuntimeError, match="between 15 and 1440"):
        _qualification_min_minutes()
    monkeypatch.setenv("QUALIFICATION_MIN_MINUTES", "15")
    assert _qualification_min_minutes() == 15


def test_reconciliation_evidence_cadence_fits_continuity_policy() -> None:
    assert LIVE_RECONCILIATION_EVIDENCE_INTERVAL_SECONDS == 30
    assert LIVE_RECONCILIATION_MAX_GAP_SECONDS == 60
    assert LIVE_RECONCILIATION_EVIDENCE_INTERVAL_SECONDS < LIVE_RECONCILIATION_MAX_GAP_SECONDS


def test_live_qualification_window_rejects_reverse_time() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)

    assert not qualification_window_is_complete(
        started_at=start,
        completed_at=start - timedelta(microseconds=1),
    )


def test_live_qualification_window_requires_the_full_fifteen_minutes() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)

    assert not qualification_window_is_complete(
        started_at=start,
        completed_at=start,
    )
    assert not qualification_window_is_complete(
        started_at=start,
        completed_at=start + timedelta(minutes=15) - timedelta(microseconds=1),
    )
    assert qualification_window_is_complete(
        started_at=start,
        completed_at=start + timedelta(minutes=15),
    )


def test_automatic_activation_cannot_be_enabled_by_policy_input() -> None:
    values = {
        "max_order_notional": "50",
        "max_position_notional": "100",
        "max_daily_loss": "20",
        "max_open_orders": 5,
        "enabled": True,
        "auto_activation_enabled": True,
    }
    with pytest.raises(ValidationError):
        RiskPolicyBody.model_validate(values)


def test_private_worker_has_no_automatic_activation_call_site() -> None:
    source = (ROOT / "src/hmt_crypto/worker/private_runner.py").read_text()
    tree = ast.parse(source)
    calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "_auto_activate_healthy_account" not in calls


def test_combined_force_open_route_is_fixed_denial() -> None:
    source = (ROOT / "src/hmt_crypto/api/platform_api.py").read_text()
    tree = ast.parse(source)
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "force_open_gates"
    )
    first = function.body[0]
    assert isinstance(first, ast.Raise)
    assert isinstance(first.exc, ast.Call)
    assert isinstance(first.exc.func, ast.Name) and first.exc.func.id == "HTTPException"
    assert {keyword.arg: ast.literal_eval(keyword.value) for keyword in first.exc.keywords} == {
        "status_code": 409,
        "detail": "staged_activation_required",
    }


def test_continuity_requires_window_edges_and_bounded_gaps() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(minutes=3)
    observations = [start + timedelta(seconds=30 * index) for index in range(7)]

    assert _continuous(observations, start=start, end=end, gap=45)
    assert not _continuous(observations[2:], start=start, end=end, gap=45)
    assert not _continuous(observations[:-2], start=start, end=end, gap=45)


def test_continuity_rejects_an_internal_gap() -> None:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    end = start + timedelta(minutes=3)
    observations = [
        start,
        start + timedelta(seconds=30),
        start + timedelta(seconds=120),
        end,
    ]

    assert not _continuous(observations, start=start, end=end, gap=45)


def test_approved_risk_scope_uses_semantic_decimal_values() -> None:
    scope = canonical_risk_policy_scope(
        enabled=True,
        limit_currency="inr",
        usd_inr_rate="100.000000",
        max_order_notional="50.000000000000000000",
        max_position_notional="100.0",
        max_daily_loss="20.00",
        max_open_orders=5,
        max_inflight_signals=5,
    )

    assert scope == APPROVED_LIVE_RISK_SCOPE
    assert risk_scope_is_approved(scope)


def test_changed_risk_scope_requires_requalification() -> None:
    scope = canonical_risk_policy_scope(
        enabled=True,
        limit_currency="INR",
        usd_inr_rate="100",
        max_order_notional="51",
        max_position_notional="100",
        max_daily_loss="20",
        max_open_orders=5,
        max_inflight_signals=5,
    )

    assert not risk_scope_is_approved(scope)
