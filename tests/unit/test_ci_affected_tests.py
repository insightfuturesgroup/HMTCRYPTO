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
def test_python_or_non_backend_changes_allow_dependency_selection(paths, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for path in paths:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("value = 1\n")
    assert ci_affected_tests.requires_full_suite(paths) == (
        False,
        "dependency selection is safe",
    )


def test_empty_diff_fails_closed():
    assert ci_affected_tests.requires_full_suite(())[0] is True


@pytest.mark.parametrize(
    ("before", "after", "allowed"),
    [
        (
            "def test_mount():\n assert 'old' in 'mount'",
            "def test_mount():\n assert 'new' in 'mount'",
            True,
        ),
        ("def test_mount():\n assert 3 == 4", "def test_mount():\n assert 4 == 4", True),
        ("def test_mount():\n assert True", "def test_mount():\n pass", False),
        (
            "def test_mount():\n assert True",
            "import pytest\ndef test_mount():\n assert True",
            False,
        ),
        ("def test_mount():\n assert True", "def test_mount():\n __import__('plugin')", False),
    ],
)
def test_direct_selection_only_admits_literal_contract_corrections(
    tmp_path, monkeypatch, before, after, allowed
):
    monkeypatch.chdir(tmp_path)
    path = "tests/unit/test_deployment_profiles.py"
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    file.write_text(after)
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, before, "")
    )
    assert ci_affected_tests.direct_tests((path,), "base") == ((path,) if allowed else ())


@pytest.mark.parametrize(
    "paths",
    [
        (),
        ("tests/conftest.py",),
        ("src/example.py",),
        ("tests/unit/test_deployment_profiles.py", "src/example.py"),
    ],
)
def test_direct_selection_rejects_mixed_or_unreviewed_changes(paths):
    assert ci_affected_tests.direct_tests(paths, "base") == ()


@pytest.mark.parametrize(
    "path",
    [
        "src/hmt_crypto/api/platform_auth.py",
        "src/hmt_crypto/api/secret_store.py",
        "src/hmt_crypto/persistence/repository.py",
        "src/hmt_crypto/exchange/orders.py",
        "src/hmt_crypto/dispatch/worker.py",
        "src/hmt_crypto/data.sql",
        "src/hmt_crypto/data.json",
    ],
)
def test_sensitive_changes_cannot_use_dependency_selection(path):
    assert ci_affected_tests.requires_full_suite((path,))[0]


@pytest.mark.parametrize("source", ["import importlib", "query = 'DELETE FROM rows'"])
def test_dynamic_or_sql_backend_change_forces_full(tmp_path, monkeypatch, source):
    monkeypatch.chdir(tmp_path)
    file = tmp_path / "src/example.py"
    file.parent.mkdir()
    file.write_text(source)
    assert ci_affected_tests.requires_full_suite(("src/example.py",))[0]


def test_cli_reads_only_git_diff(monkeypatch, capsys, tmp_path):
    monkeypatch.chdir(tmp_path)
    file = tmp_path / "src/hmt_crypto/api/server.py"
    file.parent.mkdir(parents=True)
    file.write_text("value = 1\n")
    seen = []

    def fake_run(command, **kwargs):
        seen.append((command, kwargs))
        return subprocess.CompletedProcess(command, 0, "src/hmt_crypto/api/server.py\n", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("sys.argv", ["ci_affected_tests.py", "--base", "abc123"])
    assert ci_affected_tests.main() == 0
    assert seen[0][0] == ["git", "diff", "--name-only", "abc123...HEAD"]
    assert "mode=affected" in capsys.readouterr().out
