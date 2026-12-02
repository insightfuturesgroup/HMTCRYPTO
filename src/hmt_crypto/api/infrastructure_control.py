"""Narrow EC2 self-service controls for the single reviewed production instance."""

from __future__ import annotations

import asyncio
import importlib
import re
import urllib.request
from dataclasses import dataclass
from typing import Any, cast

_START_SCHEDULE = "hmt-weekday-start-0900-ist"
_STOP_SCHEDULE = "hmt-weekday-stop-2000-ist"
_SAFE_STOP_DOCUMENT = "hmt-safe-stop-production"
_TIME = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")


class InfrastructureControlUnavailable(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Ec2Schedule:
    enabled: bool
    start_time: str
    stop_time: str
    timezone: str
    instance_state: str


def _time_from_expression(value: object) -> str:
    if type(value) is not str:
        raise InfrastructureControlUnavailable
    match = re.fullmatch(r"cron\(([0-5]?[0-9]) ([01]?[0-9]|2[0-3]) \* \* \? \*\)", value)
    if match is None:
        raise InfrastructureControlUnavailable
    return f"{int(match.group(2)):02d}:{int(match.group(1)):02d}"


def _expression(value: str) -> str:
    if _TIME.fullmatch(value) is None:
        raise ValueError("invalid schedule time")
    hour, minute = value.split(":")
    return f"cron({int(minute)} {int(hour)} * * ? *)"


class AwsEc2Control:
    def __init__(self, *, region: str) -> None:
        boto3 = importlib.import_module("boto3")
        self._ec2: Any = boto3.client("ec2", region_name=region)
        self._scheduler: Any = boto3.client("scheduler", region_name=region)
        self._ssm: Any = boto3.client("ssm", region_name=region)

    @staticmethod
    def _instance_id() -> str:
        request = urllib.request.Request(
            "http://169.254.169.254/latest/api/token",
            method="PUT",
            headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"},
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                token = response.read().decode("ascii")
            request = urllib.request.Request(
                "http://169.254.169.254/latest/meta-data/instance-id",
                headers={"X-aws-ec2-metadata-token": token},
            )
            with urllib.request.urlopen(request, timeout=2) as response:
                instance_id = cast(bytes, response.read()).decode("ascii")
        except (OSError, UnicodeError):
            raise InfrastructureControlUnavailable from None
        if re.fullmatch(r"i-[0-9a-f]{17}", instance_id) is None:
            raise InfrastructureControlUnavailable
        return instance_id

    async def status(self) -> Ec2Schedule:
        def read() -> Ec2Schedule:
            instance_id = self._instance_id()
            start = self._scheduler.get_schedule(Name=_START_SCHEDULE)
            stop = self._scheduler.get_schedule(Name=_STOP_SCHEDULE)
            instance = self._ec2.describe_instances(InstanceIds=[instance_id])
            rows = instance.get("Reservations", [])
            values = rows[0].get("Instances", []) if len(rows) == 1 else []
            if len(values) != 1:
                raise InfrastructureControlUnavailable
            if (
                start.get("ScheduleExpressionTimezone") != "Asia/Kolkata"
                or stop.get("ScheduleExpressionTimezone") != "Asia/Kolkata"
            ):
                raise InfrastructureControlUnavailable
            return Ec2Schedule(
                enabled=start.get("State") == "ENABLED" and stop.get("State") == "ENABLED",
                start_time=_time_from_expression(start.get("ScheduleExpression")),
                stop_time=_time_from_expression(stop.get("ScheduleExpression")),
                timezone="Asia/Kolkata",
                instance_state=str(values[0].get("State", {}).get("Name", "unknown")),
            )

        try:
            return await asyncio.to_thread(read)
        except InfrastructureControlUnavailable:
            raise
        except Exception:
            raise InfrastructureControlUnavailable from None

    async def update(self, *, enabled: bool, start_time: str, stop_time: str) -> Ec2Schedule:
        if not start_time < stop_time:
            raise ValueError("start must precede stop")

        def apply() -> None:
            for name, value in ((_START_SCHEDULE, start_time), (_STOP_SCHEDULE, stop_time)):
                current = self._scheduler.get_schedule(Name=name)
                self._scheduler.update_schedule(
                    Name=name,
                    Description=current.get("Description", ""),
                    FlexibleTimeWindow=current["FlexibleTimeWindow"],
                    ScheduleExpression=_expression(value),
                    ScheduleExpressionTimezone="Asia/Kolkata",
                    State="ENABLED" if enabled else "DISABLED",
                    Target=current["Target"],
                )

        try:
            await asyncio.to_thread(apply)
            return await self.status()
        except ValueError:
            raise
        except Exception:
            raise InfrastructureControlUnavailable from None

    async def stop(self) -> None:
        def apply() -> None:
            self._ssm.send_command(
                DocumentName=_SAFE_STOP_DOCUMENT,
                InstanceIds=[self._instance_id()],
            )

        try:
            await asyncio.to_thread(apply)
        except Exception:
            raise InfrastructureControlUnavailable from None


__all__ = [
    "AwsEc2Control",
    "Ec2Schedule",
    "InfrastructureControlUnavailable",
]
