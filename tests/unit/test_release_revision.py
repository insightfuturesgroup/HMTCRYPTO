"""The EC2 release check uses the reachable pooler without weakening migrations."""

from __future__ import annotations

import ssl

import pytest

from hmt_crypto.persistence.release_revision import (
    RevisionCheckError,
    pooler_target,
    verify,
)

pytestmark = pytest.mark.unit
PROJECT = "abcdefghijklmnopqrst"


def _environment() -> dict[str, str]:
    return {
        "DATABASE_URL": (
            "postgresql+asyncpg://hmt_crypto_app."
            f"{PROJECT}:runtime-fixture@aws-1-ap-south-1.pooler.supabase.com:5432/postgres"
        ),
        "DATABASE_MIGRATION_URL": (
            f"postgresql+asyncpg://postgres:owner-fixture@db.{PROJECT}.supabase.co:5432/postgres"
        ),
        "DATABASE_MIGRATION_CA_FILE": "/run/secrets/supabase-prod-ca.crt",
    }


def test_owner_revision_target_uses_runtime_pooler_without_retaining_runtime_password() -> None:
    target = pooler_target(_environment())

    assert target.host == "aws-1-ap-south-1.pooler.supabase.com"
    assert target.username == f"postgres.{PROJECT}"
    assert target.password == "owner-fixture"
    assert "runtime-fixture" not in repr(target)
    assert "owner-fixture" not in repr(target)


def test_revision_target_rejects_cross_project_owner() -> None:
    environment = _environment()
    environment["DATABASE_MIGRATION_URL"] = environment["DATABASE_MIGRATION_URL"].replace(
        PROJECT, "zyxwvutsrqponmlkjihg"
    )

    with pytest.raises(RevisionCheckError):
        pooler_target(environment)


@pytest.mark.asyncio
async def test_revision_check_is_one_read_only_query(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []

    class Connection:
        async def fetchval(self, statement: str) -> str:
            calls.append(("query", statement))
            return "phase36_manual_activation_v1"

        async def close(self) -> None:
            calls.append(("close", None))

    async def connect(**kwargs):
        calls.append(("connect", kwargs))
        return Connection()

    monkeypatch.setattr("hmt_crypto.persistence.release_revision.asyncpg.connect", connect)
    monkeypatch.setattr(
        "hmt_crypto.persistence.release_revision.ssl.create_default_context",
        lambda **_kwargs: ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    )

    await verify("phase36_manual_activation_v1", _environment())

    assert calls[1] == (
        "query",
        "SELECT version_num FROM public.hmt_crypto_alembic_version",
    )
    assert calls[2] == ("close", None)
    connect_values = calls[0][1]
    assert isinstance(connect_values, dict)
    assert connect_values["host"].endswith(".pooler.supabase.com")
    assert connect_values["user"] == f"postgres.{PROJECT}"
