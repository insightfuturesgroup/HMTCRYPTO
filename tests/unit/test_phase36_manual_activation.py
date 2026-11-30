"""Manual staged activation is enforced by API, worker, ORM and migration."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from hmt_crypto.persistence.models import AccountRiskPolicy

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/phase36_manual_activation_v1.py"


def _load_migration() -> ModuleType:
    specification = importlib.util.spec_from_file_location(
        "phase36_manual_activation_v1", MIGRATION
    )
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


def test_phase36_is_forward_only_for_existing_policy_values() -> None:
    migration = _load_migration()
    assert migration.revision == "phase36_manual_activation_v1"
    assert migration.down_revision == "phase35_account_scope_v1"
    source = MIGRATION.read_text()
    assert "SET auto_activation_enabled = false" in source
    assert "WHERE auto_activation_enabled" in source
    assert "postgresql_not_valid=True" in source
    assert "VALIDATE CONSTRAINT ck_account_risk_policies_auto_activation_disabled" in source
    downgrade = source.split("def downgrade()", 1)[1]
    assert "auto_activation_enabled = true" not in downgrade


def test_account_risk_policy_metadata_forbids_automatic_activation() -> None:
    constraints = {
        constraint.name: str(constraint.sqltext)
        for constraint in AccountRiskPolicy.__table__.constraints
        if hasattr(constraint, "sqltext")
    }
    assert constraints["ck_account_risk_policies_auto_activation_disabled"] == (
        "auto_activation_enabled = false"
    )
