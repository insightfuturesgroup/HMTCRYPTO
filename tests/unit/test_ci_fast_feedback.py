from pathlib import Path

ROOT = Path(__file__).parents[2]
VERIFY = (ROOT / ".github/workflows/verify.yml").read_text()
ECR = (ROOT / ".github/workflows/build-arm64-ecr.yml").read_text()

PG_FILES = {
    "test_audit_boolean_postgresql_acceptance.py",
    "test_exact_decimal_postgresql_acceptance.py",
    "test_function_acl_postgresql_acceptance.py",
    "test_migration_postgresql_acceptance.py",
    "test_repository_postgresql_acceptance.py",
}


def test_pr_postgres_command_names_every_live_module():
    for filename in PG_FILES:
        assert f"tests/integration/{filename}" in VERIFY
    assert "-p tools.ci_pytest_policy" in VERIFY


def test_complete_suites_and_schedule_are_removed():
    assert "--testmon-noselect" not in VERIFY
    assert "pytest-testmon-main-py313" in VERIFY
    assert "schedule:" not in VERIFY
    assert "complete offline fallback" not in VERIFY
    assert "Run complete suite" not in VERIFY
    assert "full-suite-pg17" not in VERIFY


def test_postgres_is_classifier_gated_and_targeted():
    assert "pg_relevant: ${{ steps.classify.outputs.pg_relevant }}" in VERIFY
    assert "needs.event-policy.outputs.pg_relevant == 'true'" in VERIFY
    assert "postgres-acceptance-pg17" in VERIFY


def test_manual_hygiene_release_is_targeted_and_exact_sha_deployable():
    assert "hygiene_release:" in VERIFY
    assert "format('{0}^', github.sha)" in VERIFY
    assert "hygiene_run_id:" in ECR
    assert 'test "$(jq -r .head_sha <<<"$run_json")" = "$RELEASE_SHA"' in ECR
    for job in ("event-policy", "backend", "ui", "deployment-shape"):
        assert job in ECR
    assert '.conclusion == "success" or .conclusion == "skipped"' in ECR


def test_pr_selection_uses_bounded_fallback_and_keeps_mandatory_safety():
    assert "tools/ci_affected_tests.py" in VERIFY
    assert "cache-matched-key" in VERIFY
    assert "SELECTION_MODE\" == 'full'" in VERIFY
    assert "bounded fail-closed regression set selected" in VERIFY
    assert "-m safety" in VERIFY


def test_affected_test_fallback_is_pr_only_not_a_main_release_gate():
    assert (
        "if: github.event_name == 'pull_request' && needs.event-policy.outputs.run == 'true'"
    ) in VERIFY


def test_ecr_admission_requires_successful_exact_sha_main_hygiene_run():
    assert "actions: read" in ECR
    assert "actions/runs?branch=main&event=push&status=completed" in ECR
    assert '.path == \\".github/workflows/verify.yml\\"' in ECR
    assert "postgres-acceptance" in ECR
    assert 'conclusion == "success" or .conclusion == "skipped"' in ECR
