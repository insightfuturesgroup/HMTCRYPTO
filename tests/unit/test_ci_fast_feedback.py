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


def test_full_suite_and_dependency_cache_are_both_preserved():
    assert "--testmon-noselect" in VERIFY
    assert "pytest-testmon-main-py313" in VERIFY
    assert "schedule:" in VERIFY
    assert 'cron: "30 20 * * *"' in VERIFY
    assert "full-suite-pg17" in VERIFY


def test_complete_suite_is_nightly_or_manual_not_main_push():
    assert (
        'if { [ "$GITHUB_EVENT_NAME" = workflow_dispatch ] '
        '&& [ "${{ inputs.hygiene_release }}" != true ]; } || \\\n'
        '            [ "$GITHUB_EVENT_NAME" = schedule ]'
    ) in VERIFY
    assert '[ "$GITHUB_REF_NAME" = main ]; }; then' not in VERIFY


def test_manual_hygiene_release_is_targeted_and_exact_sha_deployable():
    assert "hygiene_release:" in VERIFY
    postgres_job = VERIFY.split("  postgres-acceptance:", 1)[1].split("  deployment-shape:", 1)[0]
    assert (
        "!(github.event_name == 'workflow_dispatch' && inputs.hygiene_release == true)"
    ) in postgres_job
    assert "format('{0}^', github.sha)" in VERIFY
    assert "hygiene_run_id:" in ECR
    assert 'test "$(jq -r .head_sha <<<"$run_json")" = "$RELEASE_SHA"' in ECR
    for job in ("event-policy", "backend", "ui", "deployment-shape"):
        assert job in ECR
    assert 'select(.name == "postgres-acceptance" and .conclusion == "skipped")' in ECR


def test_pr_selection_fails_closed_and_keeps_mandatory_safety():
    assert "tools/ci_affected_tests.py" in VERIFY
    assert "cache-matched-key" in VERIFY
    assert "SELECTION_MODE\" == 'full'" in VERIFY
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
    assert 'conclusion == "success"' in ECR
