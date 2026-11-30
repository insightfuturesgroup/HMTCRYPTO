"""The post-UI image workflow is manual, OIDC-only and digest-pinned."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/build-arm64-ecr.yml"
OVERRIDE = ROOT / "deploy/ec2/docker-compose.ecr.yml"


def test_ecr_workflow_is_manual_main_bound_and_oidc_only() -> None:
    source = WORKFLOW.read_text()
    assert "workflow_dispatch:" in source
    assert "pull_request:" not in source
    assert "push:" not in source.split("permissions:", 1)[0]
    assert "id-token: write" in source
    assert "contents: read" in source
    assert "environment: production-images" in source
    assert "mask-aws-account-id: true" in source
    assert "git merge-base --is-ancestor HEAD origin/main" in source
    assert "secrets." not in source
    assert "AWS_ACCESS_KEY_ID" not in source
    assert "AWS_SECRET_ACCESS_KEY" not in source


def test_every_workflow_action_is_pinned_to_an_immutable_sha() -> None:
    uses = re.findall(r"^\s*-?\s*uses:\s*([^\s#]+)", WORKFLOW.read_text(), re.MULTILINE)
    assert uses
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", use) for use in uses)


def test_workflow_builds_arm64_and_emits_digest_only_references() -> None:
    source = WORKFLOW.read_text()
    assert source.count("platforms: linux/arm64") == 3
    assert source.count("push: true") == 3
    assert source.count("provenance: true") == 3
    assert source.count("sbom: true") == 3
    assert "@%s\\n'" in source
    assert "sha256sum release/arm64-images.env" in source


def test_compose_override_requires_immutable_image_values() -> None:
    source = OVERRIDE.read_text()
    for variable in ("HMT_API_IMAGE", "HMT_WORKER_IMAGE", "HMT_UI_IMAGE"):
        assert f"${{{variable}:?" in source
    assert source.count("${HMT_WORKER_IMAGE:") == 2
