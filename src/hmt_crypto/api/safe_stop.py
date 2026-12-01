"""Fail-closed production shutdown eligibility shared by API and host automation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select

from hmt_crypto.persistence.db import Database
from hmt_crypto.persistence.models import (
    Account,
    AccountLiveControl,
    LiveOrderAction,
    LiveOrderSubmission,
    PlatformLiveControl,
    PrivateReconciliationSnapshot,
)


async def safe_to_stop(database: Database) -> bool:
    now = datetime.now(UTC)
    latest = (
        select(
            PrivateReconciliationSnapshot.account_id.label("account_id"),
            func.max(PrivateReconciliationSnapshot.observed_at).label("observed_at"),
        )
        .group_by(PrivateReconciliationSnapshot.account_id)
        .subquery()
    )
    async with database.transaction() as session:
        account_count = int(
            await session.scalar(
                select(func.count(Account.id)).where(
                    Account.mode == "LIVE", Account.archived_at.is_(None)
                )
            )
            or 0
        )
        snapshot_count = int(await session.scalar(select(func.count()).select_from(latest)) or 0)
        blockers = [
            int(
                await session.scalar(
                    select(func.count(PlatformLiveControl.control_key)).where(
                        PlatformLiveControl.entries_enabled.is_(True)
                    )
                )
                or 0
            ),
            int(
                await session.scalar(
                    select(func.count(AccountLiveControl.id)).where(
                        or_(
                            AccountLiveControl.entries_enabled.is_(True),
                            AccountLiveControl.exits_enabled.is_(True),
                        )
                    )
                )
                or 0
            ),
            int(
                await session.scalar(
                    select(func.count(LiveOrderSubmission.id)).where(
                        LiveOrderSubmission.status.in_(
                            ("PENDING", "CLAIMED", "PREPARED", "SENDING", "UNCERTAIN")
                        )
                    )
                )
                or 0
            ),
            int(
                await session.scalar(
                    select(func.count(LiveOrderAction.id)).where(
                        LiveOrderAction.status.in_(("PENDING", "SENDING", "UNCERTAIN"))
                    )
                )
                or 0
            ),
            int(
                await session.scalar(
                    select(func.count(PrivateReconciliationSnapshot.id))
                    .join(
                        latest,
                        and_(
                            latest.c.account_id == PrivateReconciliationSnapshot.account_id,
                            latest.c.observed_at == PrivateReconciliationSnapshot.observed_at,
                        ),
                    )
                    .where(
                        or_(
                            PrivateReconciliationSnapshot.position_count > 0,
                            PrivateReconciliationSnapshot.open_order_count > 0,
                            PrivateReconciliationSnapshot.outcome != "ready",
                            PrivateReconciliationSnapshot.complete.is_(False),
                            PrivateReconciliationSnapshot.observed_at < now - timedelta(seconds=60),
                        )
                    )
                )
                or 0
            ),
        ]
    return account_count > 0 and snapshot_count == account_count and not any(blockers)


__all__ = ["safe_to_stop"]
