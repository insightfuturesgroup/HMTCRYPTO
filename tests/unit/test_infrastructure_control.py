from __future__ import annotations

from pathlib import Path

import pytest

from hmt_crypto.api.infrastructure_control import (
    AwsEc2Control,
    InfrastructureControlUnavailable,
    _expression,
    _time_from_expression,
)


class FakeScheduler:
    def __init__(self) -> None:
        self.values = {
            "hmt-weekday-start-0900-ist": self._value("cron(0 9 * * ? *)"),
            "hmt-weekday-stop-2000-ist": self._value("cron(0 20 * * ? *)"),
        }

    @staticmethod
    def _value(expression: str) -> dict[str, object]:
        return {
            "Description": "reviewed",
            "FlexibleTimeWindow": {"Mode": "OFF"},
            "ScheduleExpression": expression,
            "ScheduleExpressionTimezone": "Asia/Kolkata",
            "State": "ENABLED",
            "Target": {"Arn": "reviewed", "RoleArn": "reviewed"},
        }

    def get_schedule(self, *, Name: str) -> dict[str, object]:
        return {"Name": Name, **self.values[Name]}

    def update_schedule(self, *, Name: str, **values: object) -> None:
        self.values[Name] = dict(values)


class FakeEc2:
    def describe_instances(self, *, InstanceIds: list[str]) -> dict[str, object]:
        assert InstanceIds == ["i-00000000000000000"]
        return {"Reservations": [{"Instances": [{"State": {"Name": "running"}}]}]}


class FakeSsm:
    def __init__(self) -> None:
        self.commands: list[dict[str, object]] = []

    def send_command(self, **values: object) -> None:
        self.commands.append(values)


def control() -> AwsEc2Control:
    value = AwsEc2Control.__new__(AwsEc2Control)
    value._scheduler = FakeScheduler()
    value._ec2 = FakeEc2()
    value._ssm = FakeSsm()
    value._instance_id = lambda: "i-00000000000000000"
    return value


def test_daily_expression_round_trip_and_validation() -> None:
    assert _expression("09:05") == "cron(5 9 * * ? *)"
    assert _time_from_expression("cron(5 9 * * ? *)") == "09:05"
    with pytest.raises(ValueError):
        _expression("9:05")
    with pytest.raises(InfrastructureControlUnavailable):
        _time_from_expression("cron(0 9 ? * MON-FRI *)")


@pytest.mark.asyncio
async def test_schedule_update_preserves_target_and_reports_actual_state() -> None:
    value = control()
    result = await value.update(enabled=True, start_time="08:30", stop_time="19:45")
    assert result.start_time == "08:30"
    assert result.stop_time == "19:45"
    assert result.instance_state == "running"
    assert value._scheduler.values["hmt-weekday-start-0900-ist"]["Target"] == {
        "Arn": "reviewed",
        "RoleArn": "reviewed",
    }


@pytest.mark.asyncio
async def test_stop_is_scoped_to_imds_instance() -> None:
    value = control()
    await value.stop()
    assert value._ssm.commands == [
        {
            "DocumentName": "hmt-safe-stop-production",
            "InstanceIds": ["i-00000000000000000"],
        }
    ]


def test_scheduled_stop_uses_reviewed_probe_not_direct_ec2_stop() -> None:
    template = Path("deploy/aws/cost-optimized-ecr-scheduler.yml").read_text()
    script = Path("ops/aws/90_safe_stop.sh").read_text()
    assert "hmt-safe-stop-production" in template
    assert "arn:aws:scheduler:::aws-sdk:ssm:sendCommand" in template
    assert "aws-sdk:ec2:stopInstances" not in template
    assert "python -m hmt_crypto.api.safe_stop_probe" in script
    assert "stop caddy ui private-worker worker api redis" in script
