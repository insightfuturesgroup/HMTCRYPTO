"""Mumbai runtime probe is read-only and identifier-safe."""

from pathlib import Path


def test_probe_checks_exact_regions_tls_and_read_only_paths() -> None:
    source = Path("ops/aws/70_verify_mumbai_runtime.sh").read_text()
    assert "placement/region" in source
    assert "ap-south-1" in source
    assert "ap-south-1\\.pooler\\.supabase\\.com" in source
    assert "ssl.create_default_context" in source
    assert 'fetchval("SELECT 1")' in source
    assert "api.india.delta.exchange/v2/products" in source
    assert "crypto.helpmetrade.club/api/v1/health/live" in source
    assert "order placement was attempted" in source
    assert "INSERT " not in source
    assert "UPDATE " not in source
    assert "DELETE " not in source
    assert "AWS_ACCESS_KEY_ID" not in source


def test_probe_never_prints_urls_or_environment_values() -> None:
    source = Path("ops/aws/70_verify_mumbai_runtime.sh").read_text()
    assert "print(raw" not in source
    assert "print(host" not in source
    assert "env |" not in source
    assert 'docker inspect "$container" >/dev/null 2>&1' in source
