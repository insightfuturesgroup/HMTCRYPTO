"""Fake-only tests for the secret-safe Supabase Cron retention operator tool."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "tools/ops_configure_audit_retention.py"


def _load() -> ModuleType:
    specification = importlib.util.spec_from_file_location("ops_configure_audit_retention", TOOL)
    assert specification is not None and specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


class _Transaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Connection:
    def __init__(self, module: ModuleType, *, installed: bool, with_job: bool) -> None:
        self.module = module
        self.installed = installed
        self.with_job = with_job
        self.executed: list[str] = []

    async def fetchval(self, query: str, *_args: object) -> object:
        if "pg_available_extensions" in query:
            return True
        if "FROM pg_extension" in query:
            return self.installed
        if "FROM pg_roles" in query:
            return True
        if "FROM hmt_crypto.api_audit_payloads" in query:
            return False
        if query == "SELECT current_user":
            return "postgres"
        if query == "SELECT current_database()":
            return "postgres"
        if "cron.schedule" in query:
            self.with_job = True
            return 7
        raise AssertionError("unexpected scalar query")

    async def fetchrow(self, query: str, *_args: object) -> Any:
        if "FROM pg_proc" in query:
            return ("postgres", True, True)
        if "FROM cron.job WHERE" in query:
            if not self.with_job:
                return None
            return (
                7,
                self.module.JOB_SCHEDULE,
                self.module.JOB_COMMAND,
                "postgres",
                "postgres",
                True,
            )
        if "FROM cron.job_run_details" in query:
            return ("succeeded", object(), True)
        raise AssertionError("unexpected row query")

    async def execute(self, query: str) -> None:
        self.executed.append(query)
        if query.startswith("CREATE EXTENSION"):
            self.installed = True

    def transaction(self) -> _Transaction:
        return _Transaction()


@pytest.mark.asyncio
async def test_dry_run_is_read_only_and_reports_available_extension(capsys: Any) -> None:
    module = _load()
    connection = _Connection(module, installed=False, with_job=False)
    await module.dry_run(connection)
    assert connection.executed == []
    output = capsys.readouterr().out
    assert "PASS: Supabase Cron available; apply would install it" in output
    assert "DRY RUN: read only" in output


@pytest.mark.asyncio
async def test_apply_installs_and_schedules_exact_bounded_command(capsys: Any) -> None:
    module = _load()
    connection = _Connection(module, installed=False, with_job=False)
    await module.apply(connection)
    assert connection.executed == ["CREATE EXTENSION pg_cron WITH SCHEMA pg_catalog"]
    assert connection.with_job is True
    assert "LIMIT 100" in module.JOB_COMMAND
    assert "FOR UPDATE SKIP LOCKED" in module.JOB_COMMAND
    assert "hmt_crypto.purge_expired_audit_payload" in module.JOB_COMMAND
    assert "PASS: bounded audit-retention cron job" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_verify_requires_exact_job_and_successful_run(capsys: Any) -> None:
    module = _load()
    connection = _Connection(module, installed=True, with_job=True)
    await module.verify(connection)
    output = capsys.readouterr().out
    assert "PASS: retention job schedule, command, database, owner and active state exact" in output
    assert "PASS: latest retention job run succeeded within three minutes" in output
    assert "PASS: no expired audit-payload backlog" in output


def test_tool_never_accepts_owner_value_from_argv_or_environment() -> None:
    source = TOOL.read_text()
    assert 'getpass.getpass("Database owner password (hidden): ")' in source
    assert 'add_argument("--password"' not in source
    assert "DATABASE_MIGRATION_URL" not in source
    assert "print(connection_url" not in source
