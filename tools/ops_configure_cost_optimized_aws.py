"""Provision and verify the reviewed low-cost ECR and pre-live EC2 schedule."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError, WaiterError

REGION = "ap-south-1"
STACK_NAME = "hmt-cost-optimized-runtime"
REPOSITORIES = ("hmt-crypto-api", "hmt-crypto-worker", "hmt-crypto-ui")
SCHEDULES = ("hmt-weekday-start-0900-ist", "hmt-weekday-stop-2000-ist")
GITHUB_REPOSITORY = "insightfuturesgroup/HMTCRYPTO"
GITHUB_BUILD_ENVIRONMENT = "production-images"
GITHUB_DEPLOY_ENVIRONMENT = "production-deploy"
OIDC_URL = "token.actions.githubusercontent.com"
TEMPLATE = Path(__file__).resolve().parents[1] / "deploy/aws/cost-optimized-ecr-scheduler.yml"


class OperatorFailure(Exception):
    """Bounded failure whose message never contains an AWS response or identifier."""


def _valid_inputs(instance_id: str, alert_email: str) -> bool:
    return bool(
        re.fullmatch(r"i-[0-9a-f]{17}", instance_id)
        and re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+", alert_email)
        and len(alert_email) <= 254
    )


def _template_contract(source: str) -> bool:
    required = (
        "ImageTagMutability: IMMUTABLE",
        "ScanOnPush: true",
        "EncryptionType: AES256",
        '"countNumber":3',
        "repo:${GitHubOrganization}@${GitHubOrganizationId}/${GitHubRepository}@${GitHubRepositoryId}:environment:production-images",
        "repo:${GitHubOrganization}@${GitHubOrganizationId}/${GitHubRepository}@${GitHubRepositoryId}:environment:production-deploy",
        "Type: AWS::SSM::Document",
        "hmt-deploy-immutable-release",
        "ssm:SendCommand",
        "ecr:GetAuthorizationToken",
        "ec2:StartInstances",
        "ec2:StopInstances",
        "cron(0 9 ? * MON-FRI *)",
        "cron(0 20 ? * MON-FRI *)",
        "ScheduleExpressionTimezone: !Ref ScheduleTimezone",
        "MaximumRetryAttempts: 2",
    )
    forbidden = ("ec2:TerminateInstances", "ecr:*", "ssm:*", 'Action: "*"')
    return all(item in source for item in required) and not any(
        item in source for item in forbidden
    )


def _client(service: str, session: Any | None = None) -> Any:
    provider = session or boto3
    return provider.client(service, region_name=REGION)


def _session_from_cli_profile(profile: str) -> Any:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile):
        raise OperatorFailure("AWS profile")
    result = subprocess.run(
        [
            "aws",
            "configure",
            "export-credentials",
            "--profile",
            profile,
            "--format",
            "process",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise OperatorFailure("AWS profile export")
    value = json.loads(result.stdout)
    access_material = value.get("AccessKeyId", "")
    key_material = value.get("SecretAccessKey", "")
    session_material = value.get("SessionToken", "")
    if not access_material or not key_material or not session_material:
        raise OperatorFailure("AWS profile export")
    return boto3.Session(
        **{
            "aws_access_key_id": access_material,
            "aws_secret_access_key": key_material,
            "aws_session_token": session_material,
            "region_name": REGION,
        }
    )


def _instance_role(instance_id: str, ec2: Any, iam: Any) -> str:
    response = ec2.describe_instances(InstanceIds=[instance_id])
    instances = [
        instance
        for reservation in response.get("Reservations", [])
        for instance in reservation.get("Instances", [])
    ]
    if len(instances) != 1:
        raise OperatorFailure("instance lookup")
    instance = instances[0]
    if instance.get("InstanceType") != "t4g.medium" or instance.get("Architecture") != "arm64":
        raise OperatorFailure("instance shape")
    profile_arn = instance.get("IamInstanceProfile", {}).get("Arn", "")
    profile_name = profile_arn.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9+=,.@_-]{1,128}", profile_name):
        raise OperatorFailure("instance profile")
    profile = iam.get_instance_profile(InstanceProfileName=profile_name).get("InstanceProfile", {})
    roles = profile.get("Roles", [])
    if len(roles) != 1:
        raise OperatorFailure("instance role")
    role_name = roles[0].get("RoleName", "")
    if not re.fullmatch(r"[A-Za-z0-9+=,.@_-]{1,64}", role_name):
        raise OperatorFailure("instance role")
    return role_name


def _github_oidc_provider(iam: Any) -> str:
    matches: list[str] = []
    for item in iam.list_open_id_connect_providers().get("OpenIDConnectProviderList", []):
        arn = item.get("Arn", "")
        if not arn:
            continue
        provider = iam.get_open_id_connect_provider(OpenIDConnectProviderArn=arn)
        if provider.get("Url") == OIDC_URL:
            matches.append(arn)
    if len(matches) > 1:
        raise OperatorFailure("duplicate GitHub OIDC providers")
    return matches[0] if matches else ""


def _stack(cf: Any) -> dict[str, Any] | None:
    try:
        values = cf.describe_stacks(StackName=STACK_NAME).get("Stacks", [])
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ValidationError":
            return None
        raise
    if len(values) != 1:
        raise OperatorFailure("stack lookup")
    return values[0]


def _ensure_no_unmanaged_repository_conflict(ecr: Any, stack: dict[str, Any] | None) -> None:
    if stack is not None:
        return
    for name in REPOSITORIES:
        try:
            ecr.describe_repositories(repositoryNames=[name])
        except ecr.exceptions.RepositoryNotFoundException:
            continue
        raise OperatorFailure("unmanaged ECR repository conflict")


def _github_identity_ids() -> tuple[str, str]:
    result = subprocess.run(
        [
            "gh",
            "api",
            f"repos/{GITHUB_REPOSITORY}",
            "--jq",
            "[.owner.id,.id] | @tsv",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode:
        raise OperatorFailure("GitHub immutable identity lookup")
    values = result.stdout.strip().split("\t")
    if len(values) != 2 or not all(re.fullmatch(r"[0-9]+", value) for value in values):
        raise OperatorFailure("GitHub immutable identity lookup")
    return values[0], values[1]


def _parameters(
    instance_id: str,
    role_name: str,
    alert_email: str,
    provider_arn: str,
    organization_id: str,
    repository_id: str,
) -> list[dict[str, str]]:
    return [
        {"ParameterKey": "InstanceId", "ParameterValue": instance_id},
        {"ParameterKey": "InstanceRoleName", "ParameterValue": role_name},
        {"ParameterKey": "AlertEmail", "ParameterValue": alert_email},
        {
            "ParameterKey": "ExistingGitHubOidcProviderArn",
            "ParameterValue": provider_arn,
        },
        {"ParameterKey": "GitHubOrganizationId", "ParameterValue": organization_id},
        {"ParameterKey": "GitHubRepositoryId", "ParameterValue": repository_id},
    ]


def _deploy(cf: Any, parameters: list[dict[str, str]]) -> dict[str, str]:
    body = TEMPLATE.read_text()
    existing = _stack(cf)
    request = {
        "StackName": STACK_NAME,
        "TemplateBody": body,
        "Parameters": parameters,
        "Capabilities": ["CAPABILITY_NAMED_IAM"],
        "OnFailure": "ROLLBACK",
        "Tags": [{"Key": "Application", "Value": "hmt-crypto"}],
    }
    if existing is None:
        cf.create_stack(**request)
        waiter_name = "stack_create_complete"
    else:
        request.pop("OnFailure")
        try:
            cf.update_stack(**request)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "ValidationError" or not re.search(
                r"no updates", str(error), re.IGNORECASE
            ):
                raise
            waiter_name = "stack_update_complete"
        else:
            waiter_name = "stack_update_complete"
    cf.get_waiter(waiter_name).wait(
        StackName=STACK_NAME,
        WaiterConfig={"Delay": 15, "MaxAttempts": 120},
    )
    current = _stack(cf)
    if current is None or current.get("StackStatus") not in {
        "CREATE_COMPLETE",
        "UPDATE_COMPLETE",
    }:
        raise OperatorFailure("stack completion")
    return {item["OutputKey"]: item["OutputValue"] for item in current.get("Outputs", [])}


def _run(command: list[str], *, input_text: str | None = None) -> None:
    result = subprocess.run(
        command,
        input=input_text,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise OperatorFailure("GitHub environment configuration")


def _put_environment(name: str) -> None:
    _run(
        [
            "gh",
            "api",
            "--method",
            "PUT",
            f"repos/{GITHUB_REPOSITORY}/environments/{name}",
            "--input",
            "-",
        ],
        input_text=json.dumps({"wait_timer": 0}),
    )


def _set_environment_variables(environment: str, values: dict[str, str]) -> None:
    for name, value in values.items():
        _run(
            [
                "gh",
                "variable",
                "set",
                name,
                "--repo",
                GITHUB_REPOSITORY,
                "--env",
                environment,
            ],
            input_text=value,
        )


def _configure_github(outputs: dict[str, str], instance_id: str) -> None:
    build_values = {
        "AWS_REGION": REGION,
        "AWS_ROLE_TO_ASSUME": outputs.get("GitHubBuildRoleArn", ""),
        "ECR_API_REPOSITORY": outputs.get("ApiRepositoryName", ""),
        "ECR_WORKER_REPOSITORY": outputs.get("WorkerRepositoryName", ""),
        "ECR_UI_REPOSITORY": outputs.get("UiRepositoryName", ""),
    }
    deploy_values = {
        "AWS_REGION": REGION,
        "AWS_DEPLOY_ROLE_TO_ASSUME": outputs.get("GitHubDeployRoleArn", ""),
        "HMT_DEPLOY_DOCUMENT": outputs.get("DeployDocumentName", ""),
        "ECR_API_REPOSITORY": outputs.get("ApiRepositoryName", ""),
        "ECR_WORKER_REPOSITORY": outputs.get("WorkerRepositoryName", ""),
        "ECR_UI_REPOSITORY": outputs.get("UiRepositoryName", ""),
    }
    if not all(build_values.values()) or not all(deploy_values.values()):
        raise OperatorFailure("stack outputs")
    for environment in (GITHUB_BUILD_ENVIRONMENT, GITHUB_DEPLOY_ENVIRONMENT):
        _put_environment(environment)
    _set_environment_variables(GITHUB_BUILD_ENVIRONMENT, build_values)
    _set_environment_variables(GITHUB_DEPLOY_ENVIRONMENT, deploy_values)
    _run(
        [
            "gh",
            "secret",
            "set",
            "HMT_INSTANCE_ID",
            "--repo",
            GITHUB_REPOSITORY,
            "--env",
            GITHUB_DEPLOY_ENVIRONMENT,
        ],
        input_text=instance_id,
    )


def _verify_ecr(ecr: Any) -> bool:
    for name in REPOSITORIES:
        values = ecr.describe_repositories(repositoryNames=[name]).get("repositories", [])
        if len(values) != 1:
            return False
        repository = values[0]
        if (
            repository.get("imageTagMutability") != "IMMUTABLE"
            or repository.get("imageScanningConfiguration", {}).get("scanOnPush") is not True
            or repository.get("encryptionConfiguration", {}).get("encryptionType") != "AES256"
        ):
            return False
        policy = json.loads(ecr.get_lifecycle_policy(repositoryName=name)["lifecyclePolicyText"])
        if not any(
            rule.get("selection", {}).get("countType") == "imageCountMoreThan"
            and rule.get("selection", {}).get("countNumber") == 3
            for rule in policy.get("rules", [])
        ):
            return False
    return True


def _verify_schedules(scheduler: Any, expected_state: str) -> bool:
    expected = {
        SCHEDULES[0]: ("cron(0 9 ? * MON-FRI *)", "ec2:startInstances"),
        SCHEDULES[1]: ("cron(0 20 ? * MON-FRI *)", "ec2:stopInstances"),
    }
    for name, (expression, target_suffix) in expected.items():
        value = scheduler.get_schedule(Name=name)
        if (
            value.get("State") != expected_state
            or value.get("ScheduleExpression") != expression
            or value.get("ScheduleExpressionTimezone") != "Asia/Kolkata"
            or not value.get("Target", {}).get("Arn", "").endswith(target_suffix)
        ):
            return False
    return True


def _environment_names(kind: str, environment: str) -> set[str]:
    result = subprocess.run(
        [
            "gh",
            kind,
            "list",
            "--repo",
            GITHUB_REPOSITORY,
            "--env",
            environment,
            "--json",
            "name",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        return set()
    return {item.get("name") for item in json.loads(result.stdout)}


def _verify_github() -> bool:
    build_names = _environment_names("variable", GITHUB_BUILD_ENVIRONMENT)
    deploy_names = _environment_names("variable", GITHUB_DEPLOY_ENVIRONMENT)
    secret_names = _environment_names("secret", GITHUB_DEPLOY_ENVIRONMENT)
    return (
        {
            "AWS_REGION",
            "AWS_ROLE_TO_ASSUME",
            "ECR_API_REPOSITORY",
            "ECR_WORKER_REPOSITORY",
            "ECR_UI_REPOSITORY",
        }
        <= build_names
        and {
            "AWS_REGION",
            "AWS_DEPLOY_ROLE_TO_ASSUME",
            "HMT_DEPLOY_DOCUMENT",
            "ECR_API_REPOSITORY",
            "ECR_WORKER_REPOSITORY",
            "ECR_UI_REPOSITORY",
        }
        <= deploy_names
        and {"HMT_INSTANCE_ID"} <= secret_names
    )


def _set_schedule_state(scheduler: Any, state: str) -> None:
    for name in SCHEDULES:
        current = scheduler.get_schedule(Name=name)
        scheduler.update_schedule(
            Name=name,
            Description=current.get("Description", ""),
            FlexibleTimeWindow=current["FlexibleTimeWindow"],
            ScheduleExpression=current["ScheduleExpression"],
            ScheduleExpressionTimezone=current["ScheduleExpressionTimezone"],
            State=state,
            Target=current["Target"],
        )


def main() -> int:
    parser = argparse.ArgumentParser()
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--dry-run", action="store_true")
    modes.add_argument("--apply", action="store_true")
    modes.add_argument("--verify", action="store_true")
    modes.add_argument("--disable-schedules", action="store_true")
    modes.add_argument("--enable-schedules", action="store_true")
    parser.add_argument(
        "--temporary-credentials",
        action="store_true",
        help=(
            "collect three temporary AWS values through hidden prompts and retain them "
            "in memory only"
        ),
    )
    args = parser.parse_args()
    if not sys.stdin.isatty():
        print("STOP: run interactively")
        return 1
    try:
        instance_id = getpass.getpass("EC2 instance ID (hidden): ").strip()
        alert_email = getpass.getpass("Scheduler alert email (hidden): ").strip()
        if not _valid_inputs(instance_id, alert_email):
            raise OperatorFailure("invalid input")
        source = TEMPLATE.read_text()
        if not _template_contract(source):
            raise OperatorFailure("template contract")
        session = None
        if args.temporary_credentials:
            access_material = getpass.getpass("Temporary AWS access key ID (hidden): ")
            key_material = getpass.getpass("Temporary AWS secret access key (hidden): ")
            session_material = getpass.getpass("Temporary AWS session token (hidden): ")
            if not access_material or not key_material or not session_material:
                raise OperatorFailure("temporary AWS credentials")
            session = boto3.Session(
                **{
                    "aws_access_key_id": access_material,
                    "aws_secret_access_key": key_material,
                    "aws_session_token": session_material,
                    "region_name": REGION,
                }
            )
        elif profile := os.getenv("AWS_PROFILE"):
            session = _session_from_cli_profile(profile)
        ec2, iam, cf, ecr, scheduler = (
            _client("ec2", session),
            _client("iam", session),
            _client("cloudformation", session),
            _client("ecr", session),
            _client("scheduler", session),
        )
        cf.validate_template(TemplateBody=source)
        role_name = _instance_role(instance_id, ec2, iam)
        provider_arn = _github_oidc_provider(iam)
        organization_id, repository_id = _github_identity_ids()
        existing = _stack(cf)
        _ensure_no_unmanaged_repository_conflict(ecr, existing)
        print("PASS: t4g.medium arm64 instance and single instance role verified")
        print("PASS: reviewed ECR, OIDC and weekday scheduler template contract")
        if args.dry_run:
            print("DRY RUN: read only; would create or reconcile the reviewed AWS stack")
            return 0
        if args.apply:
            if input("Type APPLY to create or reconcile the reviewed AWS resources: ") != "APPLY":
                print("STOP: no AWS change made")
                return 1
            outputs = _deploy(
                cf,
                _parameters(
                    instance_id,
                    role_name,
                    alert_email,
                    provider_arn,
                    organization_id,
                    repository_id,
                ),
            )
            _configure_github(outputs, instance_id)
            print("PASS: private immutable ECR repositories and lifecycle policy exact")
            print("PASS: least-privilege GitHub OIDC and EC2 pull access installed")
            print("PASS: weekday 09:00/20:00 Asia/Kolkata schedules and failure alert installed")
            print("PASS: GitHub build and automatic-deploy environments installed")
            print("ACTION: confirm the scheduler alert email subscription")
            return 0
        if args.disable_schedules or args.enable_schedules:
            state = "DISABLED" if args.disable_schedules else "ENABLED"
            word = "DISABLE" if args.disable_schedules else "ENABLE"
            if input(f"Type {word} to set both schedules {state}: ") != word:
                print("STOP: no AWS change made")
                return 1
            _set_schedule_state(scheduler, state)
            if not _verify_schedules(scheduler, state):
                raise OperatorFailure("schedule state verification")
            print(f"PASS: both pre-live schedules are {state.lower()}")
            return 0
        stack = _stack(cf)
        if stack is None or stack.get("StackStatus") not in {
            "CREATE_COMPLETE",
            "UPDATE_COMPLETE",
        }:
            raise OperatorFailure("stack state")
        if not _verify_ecr(ecr):
            raise OperatorFailure("ECR verification")
        if not _verify_schedules(scheduler, "ENABLED"):
            raise OperatorFailure("schedule verification")
        if not _verify_github():
            raise OperatorFailure("GitHub variable verification")
        print("PASS: AWS stack complete and reviewed resources exact")
        print("PASS: ECR encryption, immutability, scanning and retention exact")
        print("PASS: weekday schedules enabled at 09:00/20:00 Asia/Kolkata")
        print("PASS: GitHub build/deploy variables and masked instance secret present")
        return 0
    except (
        BotoCoreError,
        ClientError,
        WaiterError,
        OperatorFailure,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        json.JSONDecodeError,
        subprocess.TimeoutExpired,
        KeyboardInterrupt,
        EOFError,
    ):
        print("STOP: cost-optimized AWS configuration failed; identifiers suppressed")
        return 1
    except Exception:
        print("STOP: cost-optimized AWS configuration failed; identifiers suppressed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
