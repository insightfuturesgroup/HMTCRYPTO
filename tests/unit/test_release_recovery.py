"""Recovery is explicit, exact-SHA and cannot admit application changes."""

from pathlib import Path

import pytest

from tools.release_recovery import (
    ALLOWED,
    BASELINE,
    BASELINE_RUN,
    REQUIRED_JOBS,
    eligible,
    verify_baseline,
    verify_recovery,
)


def test_only_reviewed_test_and_admission_files_may_change():
    assert eligible(list(ALLOWED))
    assert not eligible([])
    for path in (
        "src/hmt_crypto/oms/kill_worker.py",
        "migrations/versions/new.py",
        "ui/src/App.tsx",
        "Dockerfile",
        "pyproject.toml",
        "deploy/Caddyfile",
        "tools/ci_pytest_policy.py",
        "tools/ci_expected_failures.json",
        "docker-compose.ec2.yml",
        "ops/aws/80_deploy_ecr_release.sh",
        "tools/public_identifier_fingerprints.json",
    ):
        assert not eligible([*ALLOWED, path])


def baseline():
    return {
        "id": BASELINE_RUN,
        "head_sha": BASELINE,
        "event": "pull_request",
        "path": ".github/workflows/verify.yml",
        "status": "completed",
        "conclusion": "success",
    }, [{"name": name, "conclusion": "success"} for name in REQUIRED_JOBS]


def test_baseline_requires_every_green_job():
    run, jobs = baseline()
    verify_baseline(run, jobs)
    for index in range(len(jobs)):
        with pytest.raises(ValueError):
            verify_baseline(run, jobs[:index] + jobs[index + 1 :])
    with pytest.raises(ValueError):
        verify_baseline(run, jobs + [jobs[0]])


@pytest.mark.parametrize(
    "field,value",
    [
        ("head_sha", "wrong"),
        ("id", 1),
        ("event", "push"),
        ("status", "in_progress"),
        ("conclusion", "failure"),
        ("path", "other.yml"),
    ],
)
def test_old_or_wrong_baseline_cannot_authorize_release(field, value):
    run, jobs = baseline()
    run[field] = value
    with pytest.raises(ValueError):
        verify_baseline(run, jobs)


def test_recovery_requires_exact_commit_and_all_manual_jobs():
    run, _ = baseline()
    run.update(event="workflow_dispatch", head_sha="a" * 40)
    jobs = [
        {"name": name, "conclusion": "success"}
        for name in ("event-policy", "targeted-recovery", "deployment-shape")
    ]
    verify_recovery(run, jobs, "a" * 40)
    with pytest.raises(ValueError):
        verify_recovery(run, jobs, "b" * 40)
    for state in ("skipped", "failure", "cancelled", None):
        jobs[1]["conclusion"] = state
        with pytest.raises(ValueError):
            verify_recovery(run, jobs, "a" * 40)
    jobs[1]["conclusion"] = "success"
    run["event"] = "push"
    with pytest.raises(ValueError):
        verify_recovery(run, jobs, "a" * 40)


def test_manual_only_workflow_keeps_safety_and_no_full_suite_in_recovery_job():
    source = Path(".github/workflows/verify.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.targeted_recovery == true" in source
    job = source.split("\n  targeted-recovery:\n")[1].split("\n  deployment-shape:")[0]
    assert "--verify-evidence" in job
    assert job.index("docker build --target test") < job.index("generate_migration_baseline.py")
    assert "python tools/generate_migration_baseline.py" in job
    assert "test_kill_workflow_worker.py" in job
    assert "-m safety" in job
    assert "--network none" in job
    assert "--testmon" not in job
    assert "--junitxml=/test-results/targeted-recovery.xml" in job
    assert "--testmon-noselect" not in source


def test_deployment_default_still_requires_full_main_and_exception_is_explicit():
    source = Path(".github/workflows/build-arm64-ecr.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.recovery_run_id" in source
    assert '--recovery-run "$RECOVERY_RUN_ID"' in source
    assert "git merge-base --is-ancestor HEAD origin/main" in source
    assert 'test "$(jq -r .head_sha <<<"$run_json")" = "$RELEASE_SHA"' in source
    assert 'test "$(jq -r .status <<<"$run_json")" = completed' in source
    assert 'test "$(jq -r .conclusion <<<"$run_json")" = success' in source
    assert "for job in event-policy backend ui deployment-shape" in source
