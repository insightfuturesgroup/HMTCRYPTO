"""Disabled-by-default orchestration for one durable Delta Live submission."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Self
from uuid import UUID

from pydantic import Field, StrictBool, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from hmt_crypto.api.live_order_http import (
    DeltaIndiaLiveOrderHttpAdapter,
    _issue_live_dispatch_permit,
)
from hmt_crypto.api.live_order_transport import (
    LiveOrderResponseOutcome,
    classify_live_order_response,
)
from hmt_crypto.persistence.db import Database
from hmt_crypto.worker.live_submission_queue import (
    claim_next_live_submission,
    has_live_submission_recovery_debt,
    mark_live_submission_sending,
    prepare_claimed_live_submission,
    record_live_submission_outcome,
)


class LiveExecutionSettings(BaseSettings):
    """Independent activation evidence for the otherwise unreachable dispatcher."""

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        frozen=True,
        case_sensitive=True,
        hide_input_in_errors=True,
    )

    enabled: StrictBool = Field(default=False, alias="HMT_LIVE_ORDER_DISPATCH_ENABLED")
    production_writes_forbidden: StrictBool = Field(
        default=True, alias="PRODUCTION_WRITES_FORBIDDEN"
    )

    @field_validator("enabled", "production_writes_forbidden", mode="before")
    @classmethod
    def _strict_environment_boolean(cls, value: object) -> object:
        if type(value) is str and value in {"true", "false"}:
            return value == "true"
        return value

    @model_validator(mode="after")
    def _require_production_write_permission(self) -> Self:
        if self.enabled and self.production_writes_forbidden:
            raise ValueError("live dispatch requires production write permission")
        return self


@dataclass(frozen=True, slots=True)
class LiveExecutionResult:
    kind: str
    submission_id: UUID | None
    venue_request_ms: float | None = None


async def execute_one_live_submission(
    database: Database,
    *,
    settings: LiveExecutionSettings,
    account_id: UUID,
    owner_id: UUID,
    external_user_id: str,
    adapter: DeltaIndiaLiveOrderHttpAdapter,
    entries_allowed: bool = True,
) -> LiveExecutionResult:
    """Execute at most one claimed submission, with no transport retry path."""
    if (
        type(settings) is not LiveExecutionSettings
        or not settings.enabled
        or type(account_id) is not UUID
        or account_id.int == 0
        or type(owner_id) is not UUID
        or owner_id.int == 0
        or type(external_user_id) is not str
        or not 1 <= len(external_user_id) <= 128
        or type(entries_allowed) is not bool
    ):
        raise ValueError("live execution is not explicitly qualified")

    recovery_debt = await has_live_submission_recovery_debt(database, account_id=account_id)

    claim = await claim_next_live_submission(
        database,
        account_id=account_id,
        owner_id=owner_id,
        entries_allowed=entries_allowed and not recovery_debt,
    )
    if claim is None:
        return LiveExecutionResult("RECOVERY_REQUIRED" if recovery_debt else "IDLE", None)

    await prepare_claimed_live_submission(database, claim)
    sending = await mark_live_submission_sending(database, claim)
    permit = _issue_live_dispatch_permit(
        submission_id=claim.submission_id,
        body_sha256=sending.prepared.body_sha256,
        sending_evidence_sha256=sending.sending_evidence_sha256,
        expires_at=sending.permit_expires_at,
    )
    venue_request_started = time.perf_counter()
    try:
        response = await adapter.send_once(sending.prepared, permit)
        venue_request_ms = round((time.perf_counter() - venue_request_started) * 1000, 2)
        outcome = classify_live_order_response(
            prepared=sending.prepared,
            status_code=response.status_code,
            body=response.body,
            external_user_id=external_user_id,
        )
    except Exception:
        venue_request_ms = round((time.perf_counter() - venue_request_started) * 1000, 2)
        outcome = LiveOrderResponseOutcome("UNCERTAIN", None)

    await record_live_submission_outcome(database, claim, outcome)
    return LiveExecutionResult(outcome.kind, claim.submission_id, venue_request_ms)


__all__ = ["LiveExecutionResult", "LiveExecutionSettings", "execute_one_live_submission"]
