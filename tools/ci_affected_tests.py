"""Fail-closed classification for dependency-selected PR tests."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import PurePosixPath

FULL_EXACT = frozenset({"alembic.ini", "pyproject.toml"})
FULL_PREFIXES = (".github/", "migrations/", "tools/ci_")
SELECTABLE_PREFIXES = ("src/", "tests/", "tools/")
NON_CODE_PREFIXES = ("docs/", "ui/")
NON_CODE_SUFFIXES = frozenset({".md", ".txt"})
PG_EXACT = frozenset({"alembic.ini"})
PG_PREFIXES = (
    "migrations/",
    "src/hmt_crypto/persistence/",
    "tests/integration/test_audit_boolean_postgresql_acceptance.py",
    "tests/integration/test_exact_decimal_postgresql_acceptance.py",
    "tests/integration/test_function_acl_postgresql_acceptance.py",
    "tests/integration/test_migration_postgresql_acceptance.py",
    "tests/integration/test_repository_postgresql_acceptance.py",
)


def requires_full_suite(paths: tuple[str, ...]) -> tuple[bool, str]:
    if not paths:
        return True, "no changed paths resolved"
    for path in paths:
        normalized = PurePosixPath(path).as_posix()
        name = PurePosixPath(normalized).name
        if normalized in FULL_EXACT or name.startswith("Dockerfile"):
            return True, f"foundational file changed: {normalized}"
        if normalized.startswith(FULL_PREFIXES) or name == "conftest.py":
            return True, f"test foundation changed: {normalized}"
        if normalized.startswith(SELECTABLE_PREFIXES) and normalized.endswith(".py"):
            continue
        if (
            normalized.startswith(NON_CODE_PREFIXES)
            or PurePosixPath(normalized).suffix in NON_CODE_SUFFIXES
        ):
            continue
        return True, f"unmapped file changed: {normalized}"
    return False, "dependency selection is safe"


def changed_paths(base: str) -> tuple[str, ...]:
    result = subprocess.run(
        ["git", "diff", "--name-only", f"{base}...HEAD"],
        check=True,
        capture_output=True,
        text=True,
    )
    return tuple(line for line in result.stdout.splitlines() if line)


def requires_postgres(paths: tuple[str, ...], *, uncertain: bool) -> tuple[bool, str]:
    if uncertain:
        return True, "classification is fail-closed or uncertain"
    for path in paths:
        normalized = PurePosixPath(path).as_posix()
        if normalized in PG_EXACT or normalized.startswith(PG_PREFIXES):
            return True, f"PostgreSQL-relevant file changed: {normalized}"
    return False, "no PostgreSQL-relevant files changed"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    paths = changed_paths(args.base)
    full, reason = requires_full_suite(paths)
    pg_relevant, pg_reason = requires_postgres(paths, uncertain=full)
    print(f"mode={'full' if full else 'affected'}")
    print(f"reason={reason}")
    print(f"pg_relevant={'true' if pg_relevant else 'false'}")
    print(f"pg_reason={pg_reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
