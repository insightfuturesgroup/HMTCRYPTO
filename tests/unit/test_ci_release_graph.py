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
