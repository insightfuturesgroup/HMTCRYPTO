"""Patch 1c account-scope migration and ORM contracts."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from hmt_crypto.persistence import models

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = ROOT / "migrations/versions/phase35_account_scope_v1.py"


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("phase35_account_scope_v1", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_all_account_parent_foreign_keys_include_the_immutable_scope() -> None:
    for table in models.metadata.tables.values():
        for foreign_key in table.foreign_key_constraints:
            if foreign_key.referred_table.name == "accounts":
                assert {"account_id", "region", "environment", "mode"} <= set(
                    foreign_key.column_keys
                )
                assert foreign_key.onupdate == foreign_key.ondelete == "RESTRICT"


def test_phase35_covers_exactly_the_previously_unscoped_tables() -> None:
    migration = _load_migration()
    expected = {
        table.name
        for table in models.metadata.tables.values()
        if any(foreign_key.column.table.name == "accounts" for foreign_key in table.foreign_keys)
        and table.name
        in {
            "account_assignments",
            "account_live_controls",
            "account_risk_policies",
            "credential_secret_references",
            "crypto_contract_settings",
            "gtt_orders",
            "live_order_actions",
            "live_order_intents",
            "live_order_previews",
            "live_order_recovery_checks",
            "live_order_submission_events",
            "live_order_submissions",
            "live_qualification_evidence",
            "platform_notifications",
            "private_reconciliation_snapshots",
            "private_stream_evidence",
            "private_worker_leases",
            "protection_groups",
            "tradingview_configuration_accounts",
            "tradingview_signals",
            "tradingview_strategies",
            "tradingview_symbol_mappings",
        }
    }
    assert set(migration.TABLES) == expected
    assert migration.OPTIONAL == {
        "crypto_contract_settings",
        "platform_notifications",
        "tradingview_symbol_mappings",
    }


def test_phase35_uses_online_validation_and_documents_locking() -> None:
    source = MIGRATION.read_text()
    assert "postgresql_not_valid=True" in source
    assert "VALIDATE CONSTRAINT" in source
    assert "SET NOT NULL and foreign-key" in source
    assert "application" in source and "stopped" in source
