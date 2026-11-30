"""Bind every account-owned platform row to the complete account scope.

Revision ID: phase35_account_scope_v1
Revises: phase34_exact_decimal_v1

The nullable add/backfill phase avoids a table rewrite.  SET NOT NULL and foreign-key
validation take table locks, so operators must apply this migration with the application
stopped and a reviewed maintenance window.  Existing rows are validated before any old
foreign key is replaced.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "phase35_account_scope_v1"
down_revision: str | Sequence[str] | None = "phase34_exact_decimal_v1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "hmt_crypto"
TABLES = (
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
)
OPTIONAL = frozenset(
    {"crypto_contract_settings", "platform_notifications", "tradingview_symbol_mappings"}
)


def _drop_old_account_foreign_key(table: str) -> None:
    op.execute(
        sa.text(
            f"""
DO $migration$
DECLARE
    candidate text;
    candidate_count integer;
BEGIN
    SELECT min(constraint_name), count(*)
    INTO candidate, candidate_count
    FROM information_schema.table_constraints AS constraint_row
    JOIN information_schema.key_column_usage AS key_row
      USING (constraint_catalog, constraint_schema, constraint_name)
    JOIN information_schema.constraint_column_usage AS target_row
      USING (constraint_catalog, constraint_schema, constraint_name)
    WHERE constraint_row.constraint_type = 'FOREIGN KEY'
      AND constraint_row.constraint_schema = '{SCHEMA}'
      AND constraint_row.table_name = '{table}'
      AND key_row.column_name = 'account_id'
      AND target_row.table_schema = '{SCHEMA}'
      AND target_row.table_name = 'accounts'
      AND target_row.column_name = 'id';
    IF candidate_count <> 1 THEN
        RAISE EXCEPTION 'expected one account foreign key on {table}';
    END IF;
    EXECUTE format(
        'ALTER TABLE %I.%I DROP CONSTRAINT %I',
        '{SCHEMA}', '{table}', candidate
    );
END
$migration$;
"""
        )
    )


def upgrade() -> None:
    for table in TABLES:
        for column in ("region", "environment", "mode"):
            op.add_column(table, sa.Column(column, sa.String(16), nullable=True), schema=SCHEMA)
        op.execute(
            sa.text(
                f"""
UPDATE {SCHEMA}.{table} AS child
SET region = account.region,
    environment = account.environment,
    mode = account.mode
FROM {SCHEMA}.accounts AS account
WHERE child.account_id = account.id
"""
            )
        )
        if table not in OPTIONAL:
            for column in ("region", "environment", "mode"):
                op.alter_column(table, column, nullable=False, schema=SCHEMA)
        op.create_check_constraint(
            f"ck_{table}_region",
            table,
            "region IN ('india', 'global')",
            schema=SCHEMA,
        )
        op.create_check_constraint(
            f"ck_{table}_environment",
            table,
            "environment IN ('testnet', 'prod')",
            schema=SCHEMA,
        )
        op.create_check_constraint(
            f"ck_{table}_mode",
            table,
            "mode IN ('BACKTEST', 'PAPER', 'LIVE')",
            schema=SCHEMA,
        )
        if table in OPTIONAL:
            op.create_check_constraint(
                f"ck_{table}_account_scope_all_or_none",
                table,
                "(account_id IS NULL AND region IS NULL AND environment IS NULL AND mode IS NULL) "
                "OR (account_id IS NOT NULL AND region IS NOT NULL "
                "AND environment IS NOT NULL AND mode IS NOT NULL)",
                schema=SCHEMA,
            )
        _drop_old_account_foreign_key(table)
        op.create_foreign_key(
            f"fk_{table}_account_scope",
            table,
            "accounts",
            ["account_id", "region", "environment", "mode"],
            ["id", "region", "environment", "mode"],
            source_schema=SCHEMA,
            referent_schema=SCHEMA,
            onupdate="RESTRICT",
            ondelete="RESTRICT",
            postgresql_not_valid=True,
        )
        op.execute(
            sa.text(f"ALTER TABLE {SCHEMA}.{table} VALIDATE CONSTRAINT fk_{table}_account_scope")
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_constraint(f"fk_{table}_account_scope", table, type_="foreignkey", schema=SCHEMA)
        if table in OPTIONAL:
            op.drop_constraint(
                f"ck_{table}_account_scope_all_or_none", table, type_="check", schema=SCHEMA
            )
        for label in ("mode", "environment", "region"):
            op.drop_constraint(f"ck_{table}_{label}", table, type_="check", schema=SCHEMA)
        for column in ("mode", "environment", "region"):
            op.drop_column(table, column, schema=SCHEMA)
        op.create_foreign_key(
            f"fk_{table}_account_id_accounts",
            table,
            "accounts",
            ["account_id"],
            ["id"],
            source_schema=SCHEMA,
            referent_schema=SCHEMA,
            onupdate="RESTRICT",
            ondelete="RESTRICT",
        )
