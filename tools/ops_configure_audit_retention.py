"""Configure and verify the bounded Supabase Cron audit-payload purge job."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import re
import ssl
import sys
from pathlib import Path
from typing import Any

import asyncpg
from sqlalchemy.engine import URL

JOB_NAME = "hmt-audit-payload-retention-v1"
JOB_SCHEDULE = "* * * * *"
JOB_COMMAND = """WITH candidates AS (
  SELECT payload.owning_event_id, payload.payload_slot
  FROM hmt_crypto.api_audit_payloads AS payload
  WHERE payload.payload_expires_at <= clock_timestamp()
  ORDER BY payload.payload_expires_at, payload.owning_event_id, payload.payload_slot
  LIMIT 100
  FOR UPDATE SKIP LOCKED
)
SELECT hmt_crypto.purge_expired_audit_payload(
  candidate.owning_event_id,
  candidate.payload_slot
)
FROM candidates AS candidate"""


async def _prerequisites(connection: Any) -> tuple[bool, bool, str, str]:
    available = bool(
        await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_available_extensions WHERE name='pg_cron')"
        )
    )
    installed = bool(
        await connection.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname='pg_cron')"
        )
    )
    role_safe = bool(
        await connection.fetchval(
            """SELECT EXISTS (
                 SELECT 1 FROM pg_roles
                 WHERE rolname='hmt_audit_retention' AND NOT rolcanlogin
                   AND NOT rolsuper AND NOT rolcreatedb AND NOT rolcreaterole
                   AND NOT rolreplication AND NOT rolbypassrls
               )"""
        )
    )
    function_security = await connection.fetchrow(
        """SELECT owner.rolname, procedure.prosecdef,
                  procedure.proconfig = ARRAY['search_path=pg_catalog']::text[]
           FROM pg_proc AS procedure
           JOIN pg_namespace AS namespace ON namespace.oid=procedure.pronamespace
           JOIN pg_roles AS owner ON owner.oid=procedure.proowner
           WHERE namespace.nspname='hmt_crypto'
             AND procedure.proname='purge_expired_audit_payload'
             AND pg_get_function_identity_arguments(procedure.oid) =
                 'p_owning_event_id uuid, p_payload_slot text'"""
    )
    if not available or not role_safe or function_security is None:
        raise RuntimeError("retention prerequisites unavailable")
    owner, security_definer, fixed_path = function_security
    if not security_definer or not fixed_path:
        raise RuntimeError("purge function security contract failed")
    current_user = str(await connection.fetchval("SELECT current_user"))
    database = str(await connection.fetchval("SELECT current_database()"))
    if owner != current_user:
        raise RuntimeError("owner connection required")
    return available, installed, current_user, database


async def _job(connection: Any) -> Any:
    return await connection.fetchrow(
        """SELECT jobid, schedule, command, database, username, active
           FROM cron.job WHERE jobname=$1""",
        JOB_NAME,
    )


def _job_exact(row: Any, *, username: str, database: str) -> bool:
    return row is not None and tuple(row[1:]) == (
        JOB_SCHEDULE,
        JOB_COMMAND,
        database,
        username,
        True,
    )


async def dry_run(connection: Any) -> None:
    _, installed, username, database = await _prerequisites(connection)
    print("PASS: retention role and purge function security contract")
    print(
        "PASS: Supabase Cron extension installed"
        if installed
        else "PASS: Supabase Cron available; apply would install it"
    )
    if installed:
        row = await _job(connection)
        if row is not None and not _job_exact(row, username=username, database=database):
            raise RuntimeError("conflicting retention job")
        print("PASS: existing retention job exact" if row else "PASS: retention job absent")
    print("DRY RUN: read only; would install pg_cron if needed and schedule bounded purge")


async def apply(connection: Any) -> None:
    _, installed, username, database = await _prerequisites(connection)
    async with connection.transaction():
        if not installed:
            await connection.execute("CREATE EXTENSION pg_cron WITH SCHEMA pg_catalog")
        row = await _job(connection)
        if row is not None and not _job_exact(row, username=username, database=database):
            raise RuntimeError("conflicting retention job")
        if row is None:
            await connection.fetchval(
                "SELECT cron.schedule($1::text, $2::text, $3::text)",
                JOB_NAME,
                JOB_SCHEDULE,
                JOB_COMMAND,
            )
    print("PASS: bounded audit-retention cron job installed or already exact")
    print("PASS: no application, browser or runtime privilege changed")


async def verify(connection: Any) -> None:
    _, installed, username, database = await _prerequisites(connection)
    if not installed:
        raise RuntimeError("Supabase Cron not installed")
    row = await _job(connection)
    if not _job_exact(row, username=username, database=database):
        raise RuntimeError("retention job missing or changed")
    latest = await connection.fetchrow(
        """SELECT run.status, run.end_time,
                  run.end_time >= clock_timestamp() - interval '3 minutes'
           FROM cron.job_run_details AS run
           WHERE run.jobid=$1
           ORDER BY run.runid DESC LIMIT 1""",
        row[0],
    )
    print("PASS: retention job schedule, command, database, owner and active state exact")
    if latest is None:
        print("SKIPPED: retention job has not run yet; verify again after two minutes")
        return
    if latest[0] != "succeeded" or latest[1] is None or latest[2] is not True:
        raise RuntimeError("latest retention run is unsuccessful or stale")
    backlog = bool(
        await connection.fetchval(
            """SELECT EXISTS (
                 SELECT 1 FROM hmt_crypto.api_audit_payloads
                 WHERE payload_expires_at <= clock_timestamp()
               )"""
        )
    )
    if backlog:
        raise RuntimeError("expired payload backlog remains")
    print("PASS: latest retention job run succeeded within three minutes")
    print("PASS: no expired audit-payload backlog")


def _inputs() -> tuple[str, str, Path, str]:
    host = getpass.getpass("Session pooler hostname (hidden): ").strip()
    project = getpass.getpass("Project reference (hidden): ").strip()
    ca = Path(
        getpass.getpass("CA path (hidden; Enter uses ~/hmt-secrets/supabase-ca.crt): ")
        or "~/hmt-secrets/supabase-ca.crt"
    ).expanduser()
    owner_value = getpass.getpass("Database owner password (hidden): ")
    if not re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", host):
        raise ValueError("invalid pooler host")
    if not re.fullmatch(r"[a-z]{20}", project):
        raise ValueError("invalid project reference")
    if not ca.is_absolute() or not ca.is_file():
        raise ValueError("CA unavailable")
    ssl.create_default_context(cafile=str(ca))
    if not owner_value or any(character in owner_value for character in "\r\n\x00"):
        raise ValueError("invalid owner credential")
    return host, project, ca, owner_value


async def run(mode: str) -> None:
    host, project, ca, owner_value = _inputs()
    connection_url = URL.create(
        "postgresql",
        username=f"postgres.{project}",
        password=owner_value,
        host=host,
        port=5432,
        database="postgres",
    ).render_as_string(hide_password=False)
    connection = await asyncpg.connect(
        connection_url,
        ssl=ssl.create_default_context(cafile=str(ca)),
        timeout=20,
    )
    try:
        if mode == "dry-run":
            await dry_run(connection)
        elif mode == "apply":
            if input("Type APPLY to install the retention cron job: ") != "APPLY":
                print("CANCELLED: no change performed")
                return
            await apply(connection)
        else:
            await verify(connection)
    finally:
        await connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--verify", action="store_true")
    arguments = parser.parse_args()
    if not sys.stdin.isatty():
        print("STOP: run interactively in your own terminal")
        return 1
    mode = "dry-run" if arguments.dry_run else "apply" if arguments.apply else "verify"
    print(f"PLAN: audit retention {mode}; bounded Supabase Cron database job only")
    print("No gates, Delta credentials, application roles, tables or payloads are displayed")
    try:
        asyncio.run(run(mode))
        return 0
    except (Exception, KeyboardInterrupt):
        print(f"STOP: audit retention {mode} failed; diagnostics suppressed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
