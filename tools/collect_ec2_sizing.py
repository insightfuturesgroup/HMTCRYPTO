"""Collect root-only EC2 sizing evidence without external telemetry or identifiers."""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

DATA_DIR = Path("/var/lib/hmt-sizing")
SAMPLES = DATA_DIR / "samples.csv"
REQUIRED_CONTAINERS = {
    "hmt-crypto-ec2-api-1",
    "hmt-crypto-ec2-worker-1",
    "hmt-crypto-ec2-private-worker-1",
    "hmt-crypto-ec2-ui-1",
    "hmt-crypto-ec2-caddy-1",
    "hmt-crypto-ec2-redis-1",
}
FIELDS = (
    "timestamp",
    "host_cpu_pct",
    "host_memory_used_mib",
    "host_memory_pct",
    "swap_used_mib",
    "root_disk_pct",
    "container_memory_mib",
    "container_cpu_pct",
    "required_containers_running",
    "container_restart_count",
    "oom_kill_count",
)


class CollectionFailure(Exception):
    """No raw command output is included in this exception."""


def _proc_values(path: Path) -> dict[str, int]:
    values: dict[str, int] = {}
    for line in path.read_text().splitlines():
        parts = line.replace(":", "").split()
        if len(parts) >= 2 and parts[1].isdigit():
            values[parts[0]] = int(parts[1])
    return values


def _cpu_snapshot(path: Path = Path("/proc/stat")) -> tuple[int, int]:
    parts = path.read_text().splitlines()[0].split()
    if parts[0] != "cpu" or len(parts) < 8:
        raise CollectionFailure
    ticks = [int(value) for value in parts[1:]]
    idle = ticks[3] + ticks[4]
    return sum(ticks), idle


def _host_cpu_percent() -> float:
    total_a, idle_a = _cpu_snapshot()
    time.sleep(0.2)
    total_b, idle_b = _cpu_snapshot()
    total_delta = total_b - total_a
    if total_delta <= 0:
        raise CollectionFailure
    return max(0.0, min(100.0, 100.0 * (total_delta - idle_b + idle_a) / total_delta))


def _percent(value: str) -> float:
    if not value.endswith("%"):
        raise CollectionFailure
    return float(value[:-1])


def _memory_mib(value: str) -> float:
    raw = value.split("/", 1)[0].strip()
    units = (("GiB", 1024), ("MiB", 1), ("KiB", 1 / 1024), ("B", 1 / (1024 * 1024)))
    for unit, factor in units:
        if raw.endswith(unit):
            return float(raw[: -len(unit)]) * factor
    raise CollectionFailure


def _command(*arguments: str) -> str:
    result = subprocess.run(
        list(arguments), capture_output=True, text=True, timeout=20, check=False
    )
    if result.returncode:
        raise CollectionFailure
    return result.stdout


def collect() -> dict[str, str]:
    memory = _proc_values(Path("/proc/meminfo"))
    total_kib = memory.get("MemTotal", 0)
    available_kib = memory.get("MemAvailable", 0)
    if total_kib <= 0 or not 0 <= available_kib <= total_kib:
        raise CollectionFailure
    swap_total = memory.get("SwapTotal", 0)
    swap_free = memory.get("SwapFree", 0)
    disk = shutil.disk_usage("/")
    stats = [
        json.loads(line)
        for line in _command(
            "docker", "stats", "--no-stream", "--format", "{{json .}}"
        ).splitlines()
        if line.strip()
    ]
    running = set(_command("docker", "ps", "--format", "{{.Names}}").splitlines())
    known = set(_command("docker", "ps", "-a", "--format", "{{.Names}}").splitlines())
    restart_total = 0
    for name in REQUIRED_CONTAINERS:
        if name not in known:
            continue
        value = _command("docker", "inspect", "--format", "{{.RestartCount}}", name).strip()
        restart_total += int(value)
    vmstat = _proc_values(Path("/proc/vmstat"))
    return {
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "host_cpu_pct": f"{_host_cpu_percent():.2f}",
        "host_memory_used_mib": f"{(total_kib - available_kib) / 1024:.2f}",
        "host_memory_pct": f"{100 * (total_kib - available_kib) / total_kib:.2f}",
        "swap_used_mib": f"{max(0, swap_total - swap_free) / 1024:.2f}",
        "root_disk_pct": f"{100 * disk.used / disk.total:.2f}",
        "container_memory_mib": f"{sum(_memory_mib(item['MemUsage']) for item in stats):.2f}",
        "container_cpu_pct": f"{sum(_percent(item['CPUPerc']) for item in stats):.2f}",
        "required_containers_running": "1" if REQUIRED_CONTAINERS <= running else "0",
        "container_restart_count": str(restart_total),
        "oom_kill_count": str(vmstat.get("oom_kill", 0)),
    }


def append_sample(sample: dict[str, str]) -> None:
    DATA_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    exists = SAMPLES.exists()
    with SAMPLES.open("a", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(sample)
    os.chmod(SAMPLES, 0o600)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1)]


def report(now: datetime | None = None) -> bool:
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(days=7)
    with SAMPLES.open(newline="") as stream:
        rows = [
            row
            for row in csv.DictReader(stream)
            if datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")) >= cutoff
        ]
    if len(rows) < 600:
        print("FAIL: fewer than 600 five-minute running samples in the last seven days")
        return False
    timestamps = [datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")) for row in rows]
    safe = (
        max(float(row["host_memory_used_mib"]) for row in rows) <= 1331.2
        and _percentile([float(row["host_cpu_pct"]) for row in rows], 0.95) < 40
        and max(float(row["swap_used_mib"]) for row in rows) == 0
        and max(float(row["root_disk_pct"]) for row in rows) <= 70
        and min(int(row["required_containers_running"]) for row in rows) == 1
        and max(int(row["container_restart_count"]) for row in rows) == 0
        and max(int(row["oom_kill_count"]) for row in rows) == 0
        and max(timestamps) - min(timestamps) >= timedelta(days=6)
    )
    print(f"PASS: seven-day sizing evidence has {len(rows)} running samples")
    print("PASS: sizing report contains no host, account or instance identifiers")
    print(
        "PASS: t4g.small trial thresholds satisfied"
        if safe
        else "FAIL: retain t4g.medium; one or more t4g.small safety thresholds failed"
    )
    return safe


def immediate_report() -> bool:
    row = collect()
    safe = (
        float(row["host_memory_used_mib"]) <= 1024
        and float(row["host_cpu_pct"]) < 40
        and float(row["swap_used_mib"]) == 0
        and float(row["root_disk_pct"]) <= 70
        and int(row["required_containers_running"]) == 1
        and int(row["container_restart_count"]) == 0
        and int(row["oom_kill_count"]) == 0
    )
    print("PASS: immediate sizing snapshot contains no host, account or instance identifiers")
    print(
        "PASS: immediate t4g.small trial thresholds satisfied"
        if safe
        else "FAIL: retain t4g.medium; immediate trial thresholds failed"
    )
    return safe


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sample", action="store_true")
    mode.add_argument("--report", action="store_true")
    mode.add_argument("--immediate-report", action="store_true")
    args = parser.parse_args()
    try:
        if args.sample:
            append_sample(collect())
            return 0
        if args.immediate_report:
            return 0 if immediate_report() else 1
        return 0 if report() else 1
    except (CollectionFailure, OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        print("FAIL: sizing evidence collection failed; diagnostics suppressed")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
