"""Ops-6 has a fixed closed-gate, no-build start sequence."""

from pathlib import Path


def test_start_script_has_order_and_no_migration() -> None:
    source = Path("ops/aws/40_start_ui.sh").read_text()
    assert "tools/ec2_release_preflight.py" in source
    assert "--config /etc/hmt" in source
    assert "/run/hmt/" not in source
    assert "install -o root -g root -m 0444" in source
    assert "/etc/hmt/container-ca/supabase-prod-ca.crt" in source
    assert "rm -f /etc/hmt/container-ca/supabase-prod-ca.crt" not in source
    assert "disk <= 70" in source
    assert "memory >= 3500000" in source
    assert "--no-deps --no-build redis" in source
    assert "for service in api worker private-worker" in source
    assert "--no-deps --no-build ui" in source
    assert "--no-deps --no-build caddy" in source
    assert "up -d --no-deps --no-build migrate" not in source
    assert "exec -T api python -c" in source
    assert "API container did not become healthy" in source
    assert "curl -sS" not in source
    assert "--stop" in source


def test_compose_mounts_only_persistent_public_ca() -> None:
    source = Path("docker-compose.ec2.yml").read_text()
    assert (
        source.count(
            "/etc/hmt/container-ca/supabase-prod-ca.crt:/run/secrets/supabase-prod-ca.crt:ro"
        )
        == 4
    )
    assert "/etc/hmt/supabase-prod-ca.crt:/run/secrets" not in source


def test_start_and_release_keep_ca_across_reboots_and_reject_directory_target() -> None:
    for script in ("40_start_ui.sh", "80_deploy_ecr_release.sh"):
        source = Path("ops/aws", script).read_text()
        assert "/run/hmt-ca" not in source
        assert "install -o root -g root -m 0444 -T" in source
        assert "/etc/hmt/container-ca/supabase-prod-ca.crt" in source
    stop = Path("ops/aws/40_start_ui.sh").read_text().split("exit 0", 1)[0]
    assert "rm " not in stop
    assert "rmdir " not in stop
