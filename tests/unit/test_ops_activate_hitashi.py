from pathlib import Path

import pytest

from ops.aws.live_runtime_config import ConfigError, set_runtime


def _write(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(0o600)


def _config(tmp_path: Path) -> Path:
    _write(
        tmp_path / "api.env",
        "HMT_PRIVATE_READ_ONLY=true\nPRODUCTION_WRITES_FORBIDDEN=true\nKEEP=api\n",
    )
    _write(
        tmp_path / "worker.env",
        "HMT_PRIVATE_READ_ONLY=true\n"
        "PRODUCTION_WRITES_FORBIDDEN=true\n"
        "HMT_LIVE_ORDER_DISPATCH_ENABLED=false\n"
        "HMT_LIVE_ORDER_QUALIFICATION_SHA256=\n"
        "KEEP=worker\n",
    )
    return tmp_path


def test_activation_and_emergency_close_are_atomic_and_preserve_other_values(
    tmp_path: Path,
) -> None:
    config = _config(tmp_path)
    digest = "a" * 64
    set_runtime(config, activate=True, digest=digest)
    assert (config / "api.env").read_text() == (
        "HMT_PRIVATE_READ_ONLY=false\nPRODUCTION_WRITES_FORBIDDEN=false\nKEEP=api\n"
    )
    worker = (config / "worker.env").read_text()
    assert "HMT_PRIVATE_READ_ONLY=false" in worker
    assert "PRODUCTION_WRITES_FORBIDDEN=false" in worker
    assert "HMT_LIVE_ORDER_DISPATCH_ENABLED=true" in worker
    assert f"HMT_LIVE_ORDER_QUALIFICATION_SHA256={digest}" in worker
    assert "KEEP=worker" in worker
    assert (config / "api.env").stat().st_mode & 0o777 == 0o600
    assert (config / "worker.env").stat().st_mode & 0o777 == 0o600

    set_runtime(config, activate=False)
    assert "HMT_PRIVATE_READ_ONLY=true" in (config / "api.env").read_text()
    assert "PRODUCTION_WRITES_FORBIDDEN=true" in (config / "api.env").read_text()
    worker = (config / "worker.env").read_text()
    assert "PRODUCTION_WRITES_FORBIDDEN=true" in worker
    assert "HMT_LIVE_ORDER_DISPATCH_ENABLED=false" in worker
    assert "HMT_LIVE_ORDER_QUALIFICATION_SHA256=\n" in worker


def test_activation_rejects_invalid_digest_and_inconsistent_state(tmp_path: Path) -> None:
    config = _config(tmp_path)
    with pytest.raises(ConfigError, match="digest"):
        set_runtime(config, activate=True, digest="bad")
    (config / "worker.env").write_text(
        (config / "worker.env")
        .read_text()
        .replace(
            "HMT_LIVE_ORDER_DISPATCH_ENABLED=false",
            "HMT_LIVE_ORDER_DISPATCH_ENABLED=true",
        )
    )
    with pytest.raises(ConfigError, match="reviewed closed"):
        set_runtime(config, activate=True, digest="b" * 64)


def test_activation_repairs_legacy_active_api_write_flag(tmp_path: Path) -> None:
    config = _config(tmp_path)
    digest = "c" * 64
    (config / "api.env").write_text(
        "HMT_PRIVATE_READ_ONLY=false\nPRODUCTION_WRITES_FORBIDDEN=true\nKEEP=api\n"
    )
    (config / "worker.env").write_text(
        "HMT_PRIVATE_READ_ONLY=false\n"
        "PRODUCTION_WRITES_FORBIDDEN=false\n"
        "HMT_LIVE_ORDER_DISPATCH_ENABLED=true\n"
        f"HMT_LIVE_ORDER_QUALIFICATION_SHA256={digest}\n"
        "KEEP=worker\n"
    )

    set_runtime(config, activate=True, digest=digest)

    assert "PRODUCTION_WRITES_FORBIDDEN=false" in (config / "api.env").read_text()
    assert f"HMT_LIVE_ORDER_QUALIFICATION_SHA256={digest}" in (config / "worker.env").read_text()


def test_compose_does_not_override_protected_read_only_flags() -> None:
    source = Path("docker-compose.ec2.yml").read_text()
    assert "HMT_PRIVATE_READ_ONLY:" not in source


def test_operator_script_is_qualification_bound_and_has_emergency_close() -> None:
    source = Path("ops/aws/100_activate_hitashi.sh").read_text()
    assert "Qualification SHA256" in source
    assert "ACTIVATE HITASHI" in source
    assert '--activate "$qualification_sha"' in source
    assert "--close" in source
    assert "database gates remain closed" in source
    assert "--no-deps --no-build api worker private-worker" in source
    assert "docker logs" not in source
