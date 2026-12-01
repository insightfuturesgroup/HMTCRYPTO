from pathlib import Path

import pytest
import yaml

from tools.market_release import APPROVED as PREVIOUS_APPROVED
from tools.realtime_release import APPROVED, DEPLOYED, DEPLOYED_RUN, RELEASE_FILES, verify_tree


def test_realtime_release_has_separate_exact_application_and_green_predecessor():
    assert APPROVED == "3deacf90febe2fdf3416de5aa2392bbd53bd938f"
    assert PREVIOUS_APPROVED == "67e4af15d6e1feebfa60b6d737c866ce3afcb70d"
    assert DEPLOYED == "f3261122858d9656aa8c386d98dd3cc39e5d4197"
    assert DEPLOYED_RUN == 46614905772
    verify_tree([])
    verify_tree(list(RELEASE_FILES))
    for path in (
        "src/hmt_crypto/worker/quote_projection.py",
        "ui/src/PlatformApp.tsx",
        "tools/market_release.py",
        "tools/release_recovery.py",
        "migrations/schema_manifest.json",
        "tools/generate_migration_baseline.py",
        "deploy/Caddyfile",
        "pyproject.toml",
        "Dockerfile",
    ):
        with pytest.raises(ValueError):
            verify_tree([*RELEASE_FILES, path])


def test_realtime_profile_keeps_targeted_regressions_safety_and_ui_evidence():
    workflow = Path(".github/workflows/verify.yml").read_text()
    parsed = yaml.safe_load(workflow)
    jobs = parsed["jobs"]
    steps = jobs["targeted-recovery"]["steps"]
    commands = "\n".join(step.get("run", "") for step in steps)
    for required in (
        "tools/realtime_release.py",
        "test_quote_projection.py",
        "test_public_ticker_stream.py",
        "test_delta_public_ws_parsers.py",
        "test_websocket_subscriptions.py",
        "test_realtime_release.py",
        "test_phase3_module_limits.py",
        "-m safety",
        "--network none",
        "generate_migration_baseline.py",
    ):
        assert required in commands
    ui = "\n".join(step.get("run", "") for step in jobs["targeted-market-ui"]["steps"])
    for required in (
        "tools/realtime_release.py",
        "CryptoMarketRail.test.tsx",
        "marketQuoteMerge.test.ts",
        "npm run typecheck",
        "npm run lint",
        "npm run build",
    ):
        assert required in ui
    assert "inputs.realtime_recovery == true" in jobs["targeted-market-ui"]["if"]


def test_realtime_build_requires_exact_evidence_and_excludes_other_exceptions():
    workflow = yaml.safe_load(Path(".github/workflows/build-arm64-ecr.yml").read_text())
    admission = next(
        step["run"]
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("name") == "Admit reviewed main-branch commit and repository variables"
    )
    section = admission.split('if [[ -n "$REALTIME_RUN_ID" ]]; then')[1].split("elif")[0]
    assert 'test -z "$RECOVERY_RUN_ID"' in section
    assert 'test -z "$MARKET_RUN_ID"' in section
    assert 'tools/realtime_release.py --release-run "$REALTIME_RUN_ID"' in section
    assert "git merge-base --is-ancestor HEAD origin/main" in admission
    assert "postgres-acceptance" in admission
