"""The post-verify image workflow is OIDC-only, digest-pinned and bounded."""

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/build-arm64-ecr.yml"
OVERRIDE = ROOT / "deploy/ec2/docker-compose.ecr.yml"


def test_ecr_workflow_is_main_verify_bound_and_oidc_only() -> None:
    source = WORKFLOW.read_text()
    assert "workflow_dispatch:" in source
    assert "workflow_run:" in source
    assert "workflows: [verify]" in source
    assert "branches: [main]" in source
    assert "github.event.workflow_run.conclusion == 'success'" in source
    assert "github.event.workflow_run.event == 'push'" in source
    assert "pull_request:" not in source
    assert "id-token: write" in source
    assert "contents: read" in source
    assert "environment: production-images" in source
    assert "environment: production-deploy" in source
    assert "mask-aws-account-id: true" in source
    assert "git merge-base --is-ancestor HEAD origin/main" in source
    assert source.count("secrets.HMT_INSTANCE_ID") == 2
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
    assert "api_digest: ${{ steps.api.outputs.digest }}" in source
    assert "api_image: ${{ steps.manifest.outputs.api_image }}" not in source
    assert "account=$(aws sts get-caller-identity --query Account --output text)" in source
    assert 'API_IMAGE="$registry/$ECR_API_REPOSITORY@$API_DIGEST"' in source
    assert "aws ssm send-command" in source
    assert "get-command-invocation" in source
    assert "AWS-RunShellScript" not in source
    assert "server output suppressed" in source


def test_server_deploy_migrates_before_replacement_and_preserves_runtime_state() -> None:
    source = (ROOT / "ops/aws/80_deploy_ecr_release.sh").read_text()
    assert "hmt_crypto.persistence.release_revision" in source
    assert "--network host \\" in source
    assert '--env-file "$config/migration.env"' in source
    assert "alembic current" not in source
    assert '--entrypoint alembic "$api_image" upgrade head' in source
    assert source.index("upgrade head") < source.index('mv -f "$manifest_tmp" "$manifest"')
    assert "rollback()" in source
    assert "previous-arm64-images.env" in source
    assert 'sha256sum "$config/api.env"' in source
    assert 'sha256sum "$config/worker.env"' in source
    assert '[[ "$post_mode" == "$runtime_mode" ]]' in source
    assert "up -d --no-deps --no-build redis" not in source
    assert "up -d --no-deps --no-build ui caddy" not in source
    assert "tools/ec2_release_preflight.py" in source


def test_server_deploy_skips_owner_connection_only_for_equal_valid_heads() -> None:
    source = (ROOT / "ops/aws/80_deploy_ecr_release.sh").read_text()
    assert "deployed_api_image=$(awk -F=" in source
    assert '[[ "$deployed_api_image" =~ $image_pattern ]]' in source
    assert '"$deployed_api_image" heads' in source
    equal_head = (
        '[[ "$deployed_image_head" =~ ^[a-z0-9_]+$ '
        '\\\n  && "$deployed_image_head" == "$image_head" ]]'
    )
    assert equal_head in source
    assert "migration head unchanged; owner database connection not required" in source
    conditional = source.index(equal_head)
    migration = source.index('--entrypoint alembic "$api_image" upgrade head')
    assert conditional < migration
    assert source.index("\nelse\n", conditional, migration) > conditional


def test_compose_override_requires_immutable_image_values() -> None:
    source = OVERRIDE.read_text()
    for variable in ("HMT_API_IMAGE", "HMT_WORKER_IMAGE", "HMT_UI_IMAGE"):
        assert f"${{{variable}:?" in source
    assert source.count("${HMT_WORKER_IMAGE:") == 2


@pytest.mark.parametrize(
    ("sequence", "success", "expected_calls"),
    [
        (["200"], True, 1),
        (["503", "503", "200"], True, 3),
        (["transport", "200"], True, 2),
        (["302"] * 30, False, 30),
        (["503"] * 30, False, 30),
    ],
)
def test_public_health_wait_is_bounded_and_requires_200(
    tmp_path, sequence, success, expected_calls
):
    source = (ROOT / "ops/aws/80_deploy_ecr_release.sh").read_text()
    body = source.split("wait_for_public_health() {", 1)[1].split("\n}\n", 1)[0]
    function = "wait_for_public_health() {" + body + "\n}\n"
    responses = tmp_path / "responses"
    responses.write_text("\n".join(sequence) + "\n")
    calls = tmp_path / "calls"
    calls.write_text("")
    curl = tmp_path / "curl"
    curl.write_text(
        "#!/bin/sh\n"
        'echo call >> "$HMT_TEST_CALLS"\n'
        'code=$(head -n 1 "$HMT_TEST_RESPONSES")\n'
        'tail -n +2 "$HMT_TEST_RESPONSES" > "$HMT_TEST_RESPONSES.next"\n'
        'mv "$HMT_TEST_RESPONSES.next" "$HMT_TEST_RESPONSES"\n'
        'case "$code" in transport) exit 7;; *) printf "%s" "$code";; esac\n'
        '[ "$code" != 503 ]\n'
    )
    curl.chmod(0o700)
    sleep = tmp_path / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(0o700)
    result = subprocess.run(
        ["bash", "-c", function + "wait_for_public_health"],
        env={
            **os.environ,
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "HMT_TEST_CALLS": str(calls),
            "HMT_TEST_RESPONSES": str(responses),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert (result.returncode == 0) is success
    assert len(calls.read_text().splitlines()) == expected_calls
    assert result.stdout == result.stderr == ""
    assert "--max-time 3" in function
    assert "trap rollback ERR" in source
    assert source.index("trap rollback ERR") < source.rindex("wait_for_public_health")
