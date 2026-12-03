from __future__ import annotations

import subprocess

import pytest

from tools import ci_affected_tests


@pytest.mark.parametrize(
    "paths",
    [
        ("migrations/versions/revision.py",),
        ("pyproject.toml",),
        ("tests/conftest.py",),
        (".github/workflows/verify.yml",),
        ("ops/aws/40_start_ui.sh",),
        ("unknown.json",),
    ],
)
def test_foundational_or_unmapped_changes_fail_closed(paths):
    full, reason = ci_affected_tests.requires_full_suite(paths)
    assert full is True
    assert reason


@pytest.mark.parametrize(
    "paths",
    [
        ("src/hmt_crypto/api/server.py",),
        ("tests/unit/test_example.py",),
        ("tools/ops_example.py", "docs/OPERATIONS.md"),
        ("ui/src/App.tsx",),
    ],
)
def test_python_or_non_backend_changes_allow_dependency_selection(paths):
    assert ci_affected_tests.requires_full_suite(paths) == (
        False,
        "dependency selection is safe",
    )


def test_empty_diff_fails_closed():
    assert ci_affected_tests.requires_full_suite(())[0] is True


def test_postgres_relevance_is_bounded_and_fail_closed():
    assert ci_affected_tests.requires_postgres(
        ("src/hmt_crypto/persistence/repository.py",), uncertain=False
    )[0]
    assert ci_affected_tests.requires_postgres(("ui/src/App.tsx",), uncertain=False) == (
        False,
        "no PostgreSQL-relevant files changed",
    )
    assert ci_affected_tests.requires_postgres(("unknown.bin",), uncertain=True)[0]


def test_cli_reads_only_git_diff(monkeypatch, capsys):
    seen = []

    def fake_run(command, **kwargs):
        seen.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "src/hmt_crypto/api/server.py\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["ci_affected_tests.py", "--base", "abc123"])
    assert ci_affected_tests.main() == 0
    assert seen[0][0] == ["git", "diff", "--name-only", "abc123...HEAD"]
    assert "mode=affected" in capsys.readouterr().out
