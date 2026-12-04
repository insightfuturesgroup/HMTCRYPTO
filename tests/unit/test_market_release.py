"""The market release admits the approved application only and requires UI evidence."""

from pathlib import Path

import pytest

from tools.market_release import APPROVED, RELEASE_FILES, verify_market_run, verify_tree


def test_application_tree_is_pinned_not_a_source_path_allowlist():
    assert APPROVED == "67e4af15d6e1feebfa60b6d737c866ce3afcb70d"
    verify_tree([])
    verify_tree(list(RELEASE_FILES))
    for path in (
        "src/hmt_crypto/api/platform_api.py",
        "src/hmt_crypto/live_qualification_policy.py",
        "migrations/schema_manifest.json",
        "deploy/Caddyfile",
        "ui/src/PlatformApp.tsx",
        "Dockerfile",
        "pyproject.toml",
        "tools/release_recovery.py",
        "tools/check_public_identifiers.py",
    ):
        with pytest.raises(ValueError):
            verify_tree([*RELEASE_FILES, path])


def market_evidence():
    return {
        "head_sha": "a" * 40,
        "event": "workflow_dispatch",
        "path": ".github/workflows/verify.yml",
        "status": "completed",
        "conclusion": "success",
    }, [
        {"name": name, "conclusion": "success"}
        for name in ("event-policy", "targeted-recovery", "targeted-market-ui", "deployment-shape")
    ]


def test_market_evidence_requires_exact_sha_and_all_jobs():
    run, jobs = market_evidence()
    verify_market_run(run, jobs, "a" * 40)
    with pytest.raises(ValueError):
        verify_market_run(run, jobs, "b" * 40)
    for i in range(len(jobs)):
        with pytest.raises(ValueError):
            verify_market_run(run, jobs[:i] + jobs[i + 1 :], "a" * 40)
        with pytest.raises(ValueError):
            verify_market_run(run, jobs + [jobs[i]], "a" * 40)
    for state in ("failure", "cancelled", "skipped", None):
        jobs[2]["conclusion"] = state
        with pytest.raises(ValueError):
            verify_market_run(run, jobs, "a" * 40)


def test_market_release_is_manual_and_keeps_safety_and_immutable_deploy():
    verify = Path(".github/workflows/verify.yml").read_text()
    build = Path(".github/workflows/build-arm64-ecr.yml").read_text()
    assert "github.event_name == 'workflow_dispatch' && inputs.market_recovery == true" in verify
    assert "-m safety" in verify
    for test in ("test_market_events.py", "test_tradingview_only.py", "test_live_qualification.py"):
        assert test in verify
    for command in ("npm run typecheck", "npm run lint", "npm run build"):
        assert command in verify
    assert 'test -z "$RECOVERY_RUN_ID"' in build
    assert '--release-run "$MARKET_RUN_ID"' in build
    assert "git merge-base --is-ancestor HEAD origin/main" in build
    assert 'test "$(jq -r .head_sha <<<"$run_json")" = "$RELEASE_SHA"' in build
    assert 'test "$(jq -r .event <<<"$run_json")" = workflow_dispatch' in build
    assert "for job in event-policy backend ui deployment-shape" in build
    assert (
        'select(.name == "postgres-acceptance" and '
        '(.conclusion == "success" or .conclusion == "skipped"))'
    ) in build
