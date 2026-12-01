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


def test_pr_selection_fails_closed_and_keeps_mandatory_safety():
    assert "tools.ci_affected_tests" in VERIFY
    assert "cache-matched-key" in VERIFY
    assert "SELECTION_MODE\" == 'full'" in VERIFY
    assert "-m safety" in VERIFY


def test_ecr_admission_requires_successful_full_main_run():
    assert "actions: read" in ECR
    assert "verify.yml/runs" in ECR
    assert "postgres-acceptance" in ECR
    assert 'conclusion == "success"' in ECR


def test_non_backend_prs_skip_python_jobs_without_disabling_full_detector():
    for name in ("backend", "affected-tests"):
        job = VERIFY.split(f"\n  {name}:\n", 1)[1].split("    runs-on:", 1)[0]
        assert "needs.event-policy.outputs.backend_changed != 'false'" in job
    assert "backend_changed=true" in VERIFY
    assert "cache-from: type=gha,scope=test-image" in VERIFY
    assert "github.ref == 'refs/heads/main'" in VERIFY


def test_direct_contract_tests_run_before_cold_cache_fallback_and_keep_safety():
    assert VERIFY.index("SELECTION_MODE\" == 'direct'") < VERIFY.index("SELECTION_MODE\" == 'full'")
    assert "if: steps.selection.outputs.mode != 'direct'" in VERIFY
    assert '"${selected[@]}"' in VERIFY
    assert "Run mandatory non-PostgreSQL safety tests" in VERIFY
    assert "--testmon-noselect" in VERIFY
