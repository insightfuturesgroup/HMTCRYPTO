"""Fail-closed classification for dependency-selected PR tests."""

from __future__ import annotations

import argparse
import ast
import subprocess
from pathlib import Path, PurePosixPath

from tools.ci_release_graph import risky

FULL_EXACT = frozenset({"alembic.ini", "pyproject.toml"})
FULL_PREFIXES = (".github/", "migrations/", "tools/ci_")
SENSITIVE_PREFIXES = (
    "src/hmt_crypto/persistence/",
    "src/hmt_crypto/exchange/",
    "src/hmt_crypto/execution/",
    "src/hmt_crypto/risk/",
    "src/hmt_crypto/dispatch/",
)
SENSITIVE_NAMES = ("auth", "security", "secret", "session", "sign", "crypto", "credential")
SELECTABLE_PREFIXES = ("src/", "tests/", "tools/")
NON_CODE_PREFIXES = ("docs/", "ui/")
NON_CODE_SUFFIXES = frozenset({".md", ".txt"})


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
        if normalized.startswith(SENSITIVE_PREFIXES) or (
            normalized.startswith("src/") and any(word in name for word in SENSITIVE_NAMES)
        ):
            return True, f"security or data path changed: {normalized}"
        if normalized.startswith(SELECTABLE_PREFIXES) and normalized.endswith(".py"):
            file = Path(normalized)
            if not file.is_file():
                return True, f"source deleted or unavailable: {normalized}"
            try:
                if risky(ast.parse(file.read_text())):
                    return True, f"dynamic loading or SQL changed: {normalized}"
            except (OSError, SyntaxError, UnicodeError):
                return True, f"source analysis uncertain: {normalized}"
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", required=True)
    args = parser.parse_args()
    try:
        if not args.base or set(args.base) == {"0"}:
            raise ValueError("missing diff base")
        full, reason = requires_full_suite(changed_paths(args.base))
    except (ValueError, OSError, subprocess.SubprocessError):
        full, reason = True, "diff unavailable; complete offline fallback required"
    print(f"mode={'full' if full else 'affected'}")
    print(f"reason={reason}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
