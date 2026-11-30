"""Read-only release revision check through the Supabase session pooler."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import ssl
from dataclasses import dataclass, field

import asyncpg  # type: ignore[import-untyped]
from sqlalchemy.engine import make_url


class RevisionCheckError(RuntimeError):
    """A secret-safe release admission failure."""


@dataclass(frozen=True)
class PoolerTarget:
    host: str
    port: int
    database: str
    username: str
    password: str = field(repr=False)
    ca_file: str


def pooler_target(environment: dict[str, str]) -> PoolerTarget:
    """Combine the runtime pooler endpoint with the distinct owner credential."""
    try:
        runtime = make_url(environment["DATABASE_URL"])
        owner = make_url(environment["DATABASE_MIGRATION_URL"])
        ca_file = environment["DATABASE_MIGRATION_CA_FILE"]
        runtime_user = runtime.username or ""
        project = runtime_user.rsplit(".", maxsplit=1)[1]
        if (
            runtime.drivername != "postgresql+asyncpg"
            or not runtime.host
            or not runtime.host.endswith(".pooler.supabase.com")
            or runtime.port != 5432
            or not runtime.database
            or not re.fullmatch(r"[a-z]{20}", project)
            or owner.drivername != "postgresql+asyncpg"
            or owner.username != "postgres"
            or not owner.password
            or owner.host != f"db.{project}.supabase.co"
            or owner.port != 5432
            or owner.database != runtime.database
            or ca_file != "/run/secrets/supabase-prod-ca.crt"
        ):
            raise ValueError
        return PoolerTarget(
            host=runtime.host,
            port=runtime.port,
            database=runtime.database,
            username=f"postgres.{project}",
            password=owner.password,
            ca_file=ca_file,
        )
    except (IndexError, KeyError, TypeError, ValueError):
        raise RevisionCheckError("unsafe database revision configuration") from None


async def verify(expected: str, environment: dict[str, str]) -> None:
    if not re.fullmatch(r"[a-z0-9_]+", expected):
        raise RevisionCheckError("invalid expected revision")
    target = pooler_target(environment)
    connection = None
    try:
        connection = await asyncpg.connect(
            host=target.host,
            port=target.port,
            database=target.database,
            user=target.username,
            password=target.password,
            ssl=ssl.create_default_context(cafile=target.ca_file),
            timeout=20,
        )
        current = await connection.fetchval(
            "SELECT version_num FROM public.hmt_crypto_alembic_version"
        )
        if current != expected:
            raise RevisionCheckError("database revision does not match image head")
    except RevisionCheckError:
        raise
    except BaseException:
        raise RevisionCheckError("database revision check failed") from None
    finally:
        if connection is not None:
            await connection.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--expected", required=True)
    args = parser.parse_args()
    try:
        asyncio.run(verify(args.expected, dict(os.environ)))
    except RevisionCheckError:
        print("STOP: database revision check failed; no migration run")
        return 1
    print("PASS: database revision matched image head through session pooler")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
