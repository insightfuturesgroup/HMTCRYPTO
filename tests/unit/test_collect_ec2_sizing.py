"""Sizing evidence tests are filesystem/command fakes only."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tools import collect_ec2_sizing as subject


def _row(timestamp: datetime, **overrides: str) -> dict[str, str]:
    value = {
        "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
        "host_cpu_pct": "20.0",
        "host_memory_used_mib": "1000.0",
        "host_memory_pct": "25.0",
        "swap_used_mib": "0.0",
        "root_disk_pct": "45.0",
        "container_memory_mib": "800.0",
        "container_cpu_pct": "10.0",
        "required_containers_running": "1",
        "container_restart_count": "0",
        "oom_kill_count": "0",
    }
    value.update(overrides)
    return value


def _write(path: Path, rows: list[dict[str, str]]) -> None:
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=subject.FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def test_report_accepts_seven_day_safe_thresholds(tmp_path, monkeypatch, capsys) -> None:
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    start = now - timedelta(days=6, minutes=20)
    interval = (now - start) / 600
    rows = [_row(start + interval * i) for i in range(601)]
    path = tmp_path / "samples.csv"
    _write(path, rows)
    monkeypatch.setattr(subject, "SAMPLES", path)
    assert subject.report(now)
    assert "PASS: t4g.small trial thresholds satisfied" in capsys.readouterr().out


def test_report_rejects_memory_or_runtime_instability(tmp_path, monkeypatch, capsys) -> None:
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    start = now - timedelta(days=6, minutes=20)
    interval = (now - start) / 600
    rows = [_row(start + interval * i) for i in range(601)]
    rows[-1]["host_memory_used_mib"] = "1400.0"
    path = tmp_path / "samples.csv"
    _write(path, rows)
    monkeypatch.setattr(subject, "SAMPLES", path)
    assert not subject.report(now)
    assert "FAIL: retain t4g.medium" in capsys.readouterr().out


def test_report_rejects_insufficient_evidence(tmp_path, monkeypatch, capsys) -> None:
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    path = tmp_path / "samples.csv"
    _write(path, [_row(now)])
    monkeypatch.setattr(subject, "SAMPLES", path)
    assert not subject.report(now)
    assert "fewer than 600" in capsys.readouterr().out


def test_immediate_report_uses_stricter_memory_threshold(monkeypatch, capsys) -> None:
    monkeypatch.setattr(subject, "collect", lambda: _row(datetime.now(UTC)))
    assert subject.immediate_report()
    assert "immediate t4g.small trial thresholds satisfied" in capsys.readouterr().out

    monkeypatch.setattr(
        subject,
        "collect",
        lambda: _row(datetime.now(UTC), host_memory_used_mib="1024.01"),
    )
    assert not subject.immediate_report()
    assert "retain t4g.medium" in capsys.readouterr().out


def test_installer_is_root_only_and_five_minute(tmp_path) -> None:
    source = Path("ops/aws/60_install_sizing_metrics.sh").read_text()
    assert "install -d -o root -g root -m 0700 /var/lib/hmt-sizing" in source
    assert "OnUnitActiveSec=5min" in source
    assert "ReadWritePaths=/var/lib/hmt-sizing" in source
    assert "AWS_ACCESS_KEY_ID" not in source
    assert "curl" not in source


def test_docker_memory_parser_matches_longest_unit_first() -> None:
    assert subject._memory_mib("1.5GiB / 4GiB") == 1536
    assert subject._memory_mib("512MiB / 4GiB") == 512
    assert subject._memory_mib("1024KiB / 4GiB") == 1
