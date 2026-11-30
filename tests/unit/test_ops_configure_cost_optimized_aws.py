"""Cost-optimization operator tests use fake AWS clients only."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import ops_configure_cost_optimized_aws as subject


def test_template_contract_is_private_least_privilege_and_pre_live_only() -> None:
    source = subject.TEMPLATE.read_text()
    assert subject._template_contract(source)
    assert source.count("Type: AWS::ECR::Repository") == 3
    assert source.count("ImageTagMutability: IMMUTABLE") == 3
    assert source.count("ScanOnPush: true") == 3
    assert source.count("EncryptionType: AES256") == 3
    assert source.count("DeletionPolicy: Retain") == 4
    assert "ec2:TerminateInstances" not in source
    assert 'Action: "*"' not in source
    assert "AWS::EC2::VPCEndpoint" not in source
    assert "KMS::Key" not in source
    assert "State: ENABLED" in source
    assert source.count("Type: AWS::SSM::Document") == 1
    assert "environment:production-deploy" in source
    assert "@${GitHubOrganizationId}" in source
    assert "@${GitHubRepositoryId}" in source
    assert "ssm:SendCommand" in source
    assert "ssm:*" not in source
    assert "ec2:TerminateInstances" not in source


@pytest.mark.parametrize(
    ("instance_id", "email", "expected"),
    [
        ("i-" + "a" * 17, "operator@example.com", True),
        ("invalid", "operator@example.com", False),
        ("i-" + "a" * 17, "not-an-email", False),
    ],
)
def test_inputs_are_strict(instance_id: str, email: str, expected: bool) -> None:
    assert subject._valid_inputs(instance_id, email) is expected


class FakeEc2:
    def describe_instances(self, **kwargs):
        assert kwargs == {"InstanceIds": ["i-" + "a" * 17]}
        return {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceType": "t4g.medium",
                            "Architecture": "arm64",
                            "IamInstanceProfile": {"Arn": "arn:fixture/profile/hmt-profile"},
                        }
                    ]
                }
            ]
        }


class FakeIam:
    def get_instance_profile(self, **kwargs):
        assert kwargs == {"InstanceProfileName": "hmt-profile"}
        return {"InstanceProfile": {"Roles": [{"RoleName": "hmt-instance-role"}]}}


def test_instance_role_requires_reviewed_shape_and_one_role() -> None:
    assert subject._instance_role("i-" + "a" * 17, FakeEc2(), FakeIam()) == "hmt-instance-role"


def test_cli_profile_credentials_remain_in_memory(monkeypatch) -> None:
    captured = {}

    def run(*args, **kwargs):
        assert args[0] == [
            "aws",
            "configure",
            "export-credentials",
            "--profile",
            "hmt-browser",
            "--format",
            "process",
        ]
        assert kwargs["capture_output"] is True
        return SimpleNamespace(
            returncode=0,
            stdout=(
                '{"AccessKeyId":"fixture-access","SecretAccessKey":"fixture-key",'
                '"SessionToken":"fixture-session"}'
            ),
        )

    def session(**kwargs):
        captured.update(kwargs)
        return "session"

    monkeypatch.setattr(subject.subprocess, "run", run)
    monkeypatch.setattr(subject.boto3, "Session", session)
    assert subject._session_from_cli_profile("hmt-browser") == "session"
    assert captured["region_name"] == "ap-south-1"
    assert set(captured) == {
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "region_name",
    }


def test_github_immutable_ids_are_validated_and_never_printed(monkeypatch) -> None:
    def run(*args, **kwargs):
        assert args[0][:3] == ["gh", "api", "repos/insightfuturesgroup/HMTCRYPTO"]
        assert kwargs["capture_output"] is True
        return SimpleNamespace(returncode=0, stdout="12345\t67890\n")

    monkeypatch.setattr(subject.subprocess, "run", run)
    assert subject._github_identity_ids() == ("12345", "67890")
    source = Path("tools/ops_configure_cost_optimized_aws.py").read_text()
    assert "print(organization_id" not in source
    assert "print(repository_id" not in source


class FakeScheduler:
    def __init__(self) -> None:
        self.updates = []

    def get_schedule(self, *, Name):
        expression = "cron(0 9 ? * MON-FRI *)" if "start" in Name else "cron(0 20 ? * MON-FRI *)"
        target = "startInstances" if "start" in Name else "stopInstances"
        return {
            "Name": Name,
            "Description": "fixture",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "ScheduleExpression": expression,
            "ScheduleExpressionTimezone": "Asia/Kolkata",
            "State": "ENABLED",
            "Target": {"Arn": f"arn:aws:scheduler:::aws-sdk:ec2:{target}", "RoleArn": "fixture"},
        }

    def update_schedule(self, **kwargs):
        self.updates.append(kwargs)


def test_disable_updates_both_schedules_without_changing_targets() -> None:
    scheduler = FakeScheduler()
    subject._set_schedule_state(scheduler, "DISABLED")
    assert len(scheduler.updates) == 2
    assert {item["State"] for item in scheduler.updates} == {"DISABLED"}
    assert all(item["ScheduleExpressionTimezone"] == "Asia/Kolkata" for item in scheduler.updates)
    assert {item["Target"]["Arn"].rsplit(":", 1)[-1] for item in scheduler.updates} == {
        "startInstances",
        "stopInstances",
    }


def test_wrapper_uses_reviewed_python_and_never_accepts_identifiers_as_arguments() -> None:
    source = Path("ops/mac/04_configure_cost_optimized_aws.sh").read_text()
    assert "hmt-venv-3.13.10/bin/python" in source
    assert "tools/ops_configure_cost_optimized_aws.py" in source
    assert "AWS_ACCESS_KEY_ID" not in source
    assert "AWS_SECRET_ACCESS_KEY" not in source


def test_operator_output_never_prints_aws_identifiers() -> None:
    source = Path("tools/ops_configure_cost_optimized_aws.py").read_text()
    assert "identifiers suppressed" in source
    assert "print(instance_id" not in source
    assert "print(provider_arn" not in source
    assert "print(outputs" not in source
    assert "os.environ" not in source
    assert "export-credentials" in source
    assert '"aws_secret_access_key": key_material' in source
    assert '"HMT_INSTANCE_ID"' in source
    assert "input_text=instance_id" in source
    assert "print(instance_id" not in source


def test_github_configuration_separates_build_and_deploy(monkeypatch) -> None:
    calls = []

    def run(command, *, input_text=None):
        calls.append((command, input_text))

    monkeypatch.setattr(subject, "_run", run)
    subject._configure_github(
        {
            "GitHubBuildRoleArn": "arn:aws:iam::123456789012:role/build",
            "GitHubDeployRoleArn": "arn:aws:iam::123456789012:role/deploy",
            "DeployDocumentName": "hmt-deploy-immutable-release",
            "ApiRepositoryName": "api",
            "WorkerRepositoryName": "worker",
            "UiRepositoryName": "ui",
        },
        "i-" + "a" * 17,
    )
    joined = [" ".join(command) for command, _ in calls]
    assert any("production-images" in item for item in joined)
    assert any("production-deploy" in item for item in joined)
    secret_calls = [item for item in calls if item[0][1:3] == ["secret", "set"]]
    assert len(secret_calls) == 1
    assert secret_calls[0][1] == "i-" + "a" * 17
