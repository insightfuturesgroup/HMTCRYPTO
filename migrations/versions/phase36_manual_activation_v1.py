"""Forbid automatic live-gate activation at the database boundary.

Revision ID: phase36_manual_activation_v1
Revises: phase35_account_scope_v1

Run with the application stopped. The bounded UPDATE takes row locks only on
legacy policies that enabled automatic activation. Adding and validating the
check constraint takes table-level locks; validation scans the policy table.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "phase36_manual_activation_v1"
down_revision: str | Sequence[str] | None = "phase35_account_scope_v1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "hmt_crypto"
TABLE = "account_risk_policies"
CONSTRAINT = "ck_account_risk_policies_auto_activation_disabled"


def upgrade() -> None:
    """Normalize the retired flag and make manual activation immutable."""

    op.execute(
        sa.text(
            "UPDATE hmt_crypto.account_risk_policies "
            "SET auto_activation_enabled = false "
            "WHERE auto_activation_enabled"
        )
    )
    op.create_check_constraint(
        CONSTRAINT,
        TABLE,
        "auto_activation_enabled = false",
        schema=SCHEMA,
        postgresql_not_valid=True,
    )
    op.execute(
        sa.text(
            "ALTER TABLE hmt_crypto.account_risk_policies "
            "VALIDATE CONSTRAINT ck_account_risk_policies_auto_activation_disabled"
        )
    )


def downgrade() -> None:
    """Remove the invariant without re-enabling any legacy policy."""

    op.drop_constraint(CONSTRAINT, TABLE, schema=SCHEMA, type_="check")
