import ast

import pytest

from tools.ci_release_graph import graph, risky
from tools.ci_release_selection import select


@pytest.mark.parametrize(
    "source",
    [
        "import importlib",
        "__import__('foo')",
        "loader.load()",
        "statement = 'SELECT * FROM records'",
        "module = 'example.module:factory'",
        "entry_points()",
    ],
)
def test_dynamic_sql_and_string_loading_fail_closed(source):
    assert risky(ast.parse(source))


def test_graph_includes_dependencies_importers_and_shared_helpers():
    sources = {
        "src/hmt_crypto/db.py": "import sqlalchemy\nfrom hmt_crypto import money",
        "src/hmt_crypto/money.py": "value = 1",
        "tests/integration/helper.py": "from hmt_crypto import db",
        "tests/conftest.py": "from tests.integration import helper",
    }
    connected, _ = graph(sources)
    assert connected == set(sources)


def test_syntax_error_is_uncertain():
    assert graph({"src/hmt_crypto/broken.py": "("})[1]


def test_dispatch_bypasses_missing_diff():
    result = select("", True)
    assert result["release_gate"] == "wait-for-full"
    assert result["release_reason"] == "mandatory full event; diff selection bypassed"


def test_missing_diff_fails_closed():
    result = select("", False)
    assert result["mode"] == "full"
    assert result["pg_relevant"] == "true"


@pytest.mark.parametrize(
    ("paths", "backend", "ui", "pg"),
    [
        (["docs/guide.md"], "false", "false", "false"),
        (["README.md"], "false", "false", "false"),
        (["ui/src/App.tsx"], "false", "true", "false"),
        (["src/hmt_crypto/data.md"], "true", "true", "true"),
        (["docs/release-gate.md"], "true", "true", "true"),
        (["ui/src/App.tsx", "src/hmt_crypto/db.py"], "true", "true", "true"),
        (["unknown.json"], "true", "true", "true"),
        (["unknown/package.md"], "true", "true", "true"),
    ],
)
def test_risk_tiers_skip_only_known_non_backend_changes(monkeypatch, paths, backend, ui, pg):
    monkeypatch.setattr("tools.ci_release_selection.git", lambda *args: "\n".join(paths))
    monkeypatch.setattr("tools.ci_release_selection.snapshot", lambda ref: {})
    result = select("abc123", False)
    assert result["backend_changed"] == backend
    assert result["ui_changed"] == ui
    assert result["pg_relevant"] == pg


def test_full_event_does_not_skip_docs_tests():
    assert select("abc123", True)["backend_changed"] == "true"
