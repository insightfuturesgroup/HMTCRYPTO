#!/usr/bin/env python3
"""Atomically switch protected runtime flags; never print environment values."""

from __future__ import annotations

import argparse
import os
import re
import stat
import tempfile
from pathlib import Path


class ConfigError(RuntimeError):
    """Protected runtime configuration is unsafe or malformed."""


def _read(path: Path) -> tuple[list[str], dict[str, str]]:
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ConfigError("protected file mode is not 0600")
    lines = path.read_text().splitlines()
    values: dict[str, str] = {}
    for line in lines:
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key in values:
            raise ConfigError("duplicate protected environment key")
        values[key] = value
    return lines, values


def _replace(lines: list[str], changes: dict[str, str]) -> list[str]:
    remaining = set(changes)
    result: list[str] = []
    for line in lines:
        key = line.split("=", 1)[0] if "=" in line else ""
        if key in changes:
            result.append(f"{key}={changes[key]}")
            remaining.remove(key)
        else:
            result.append(line)
    if remaining:
        raise ConfigError("required protected environment key is missing")
    return result


def _atomic_write(path: Path, lines: list[str]) -> None:
    info = path.stat()
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        os.fchown(descriptor, info.st_uid, info.st_gid)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def set_runtime(config: Path, *, activate: bool, digest: str = "") -> None:
    if activate and not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ConfigError("qualification digest is invalid")
    api_path = config / "api.env"
    worker_path = config / "worker.env"
    api_lines, api = _read(api_path)
    worker_lines, worker = _read(worker_path)
    closed = (
        api.get("HMT_PRIVATE_READ_ONLY") == "true"
        and api.get("PRODUCTION_WRITES_FORBIDDEN") == "true"
        and worker.get("HMT_PRIVATE_READ_ONLY") == "true"
        and worker.get("PRODUCTION_WRITES_FORBIDDEN") == "true"
        and worker.get("HMT_LIVE_ORDER_DISPATCH_ENABLED") == "false"
        and worker.get("HMT_LIVE_ORDER_QUALIFICATION_SHA256", "") == ""
    )
    active = (
        api.get("HMT_PRIVATE_READ_ONLY") == "false"
        and api.get("PRODUCTION_WRITES_FORBIDDEN") == "false"
        and worker.get("HMT_PRIVATE_READ_ONLY") == "false"
        and worker.get("PRODUCTION_WRITES_FORBIDDEN") == "false"
        and worker.get("HMT_LIVE_ORDER_DISPATCH_ENABLED") == "true"
        and worker.get("HMT_LIVE_ORDER_QUALIFICATION_SHA256") == digest
    )
    legacy_active = (
        api.get("HMT_PRIVATE_READ_ONLY") == "false"
        and api.get("PRODUCTION_WRITES_FORBIDDEN") == "true"
        and worker.get("HMT_PRIVATE_READ_ONLY") == "false"
        and worker.get("PRODUCTION_WRITES_FORBIDDEN") == "false"
        and worker.get("HMT_LIVE_ORDER_DISPATCH_ENABLED") == "true"
        and worker.get("HMT_LIVE_ORDER_QUALIFICATION_SHA256") == digest
    )
    if activate and not (closed or active or legacy_active):
        raise ConfigError("runtime flags are not in the reviewed closed or exact active state")
    api_changes = {
        "HMT_PRIVATE_READ_ONLY": "false" if activate else "true",
        "PRODUCTION_WRITES_FORBIDDEN": "false" if activate else "true",
    }
    worker_changes = {
        "HMT_PRIVATE_READ_ONLY": "false" if activate else "true",
        "PRODUCTION_WRITES_FORBIDDEN": "false" if activate else "true",
        "HMT_LIVE_ORDER_DISPATCH_ENABLED": "true" if activate else "false",
        "HMT_LIVE_ORDER_QUALIFICATION_SHA256": digest if activate else "",
    }
    if not (activate and active):
        _atomic_write(api_path, _replace(api_lines, api_changes))
        try:
            _atomic_write(worker_path, _replace(worker_lines, worker_changes))
        except BaseException:
            _atomic_write(api_path, api_lines)
            raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--activate", metavar="QUALIFICATION_SHA256", default="")
    mode.add_argument("--close", action="store_true")
    args = parser.parse_args()
    set_runtime(args.config, activate=not args.close, digest=args.activate)
    print("PASS: protected runtime flags updated atomically")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
