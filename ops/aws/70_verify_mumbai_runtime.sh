#!/usr/bin/env bash
set -euo pipefail

token=$(curl -fsS --max-time 2 -X PUT \
  -H 'X-aws-ec2-metadata-token-ttl-seconds: 60' \
  http://169.254.169.254/latest/api/token 2>/dev/null) || {
    echo 'FAIL: EC2 region verification unavailable'
    exit 1
  }
region=$(curl -fsS --max-time 2 \
  -H "X-aws-ec2-metadata-token: $token" \
  http://169.254.169.254/latest/meta-data/placement/region 2>/dev/null) || {
    echo 'FAIL: EC2 region verification unavailable'
    exit 1
  }
unset token
if [[ "$region" != ap-south-1 ]]; then
  echo 'FAIL: EC2 is not in Mumbai ap-south-1'
  exit 1
fi
unset region
echo 'PASS: EC2 region is Mumbai ap-south-1'

container=hmt-crypto-ec2-api-1
if ! sudo docker inspect "$container" >/dev/null 2>&1; then
  echo 'FAIL: API container unavailable'
  exit 1
fi

if ! sudo docker exec -i "$container" python - <<'PY'
import asyncio
import math
import os
import re
import ssl
import time
import urllib.request

import asyncpg
from sqlalchemy import make_url


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, math.ceil(len(ordered) * fraction) - 1)]


def get_latencies(url, attempts=5):
    values = []
    for _ in range(attempts):
        started = time.perf_counter()
        with urllib.request.urlopen(url, timeout=10) as response:
            if response.status != 200:
                raise RuntimeError
            response.read(1)
        values.append((time.perf_counter() - started) * 1000)
    return values


async def database_latencies():
    raw = os.environ.get("DATABASE_URL", "")
    ca_file = os.environ.get("DATABASE_CA_FILE", "")
    parsed = make_url(raw)
    host = parsed.host or ""
    if not re.fullmatch(r"[a-z0-9-]*ap-south-1\.pooler\.supabase\.com", host):
        raise RuntimeError
    dsn = parsed.set(drivername="postgresql", query={}).render_as_string(False)
    context = ssl.create_default_context(cafile=ca_file)
    connection = await asyncpg.connect(dsn, ssl=context, timeout=10)
    try:
        values = []
        for _ in range(5):
            started = time.perf_counter()
            if await connection.fetchval("SELECT 1") != 1:
                raise RuntimeError
            values.append((time.perf_counter() - started) * 1000)
        return values
    finally:
        await connection.close()


async def main():
    database = await database_latencies()
    local_api = get_latencies("http://127.0.0.1:8000/api/v1/health/live")
    public_api = get_latencies("https://crypto.helpmetrade.club/api/v1/health/live", 3)
    delta_public = get_latencies("https://api.india.delta.exchange/v2/products", 3)
    print("PASS: runtime database uses the Mumbai Supabase session pooler with verified TLS")
    print(f"INFO: database SELECT 1 p50={percentile(database, 0.50):.1f}ms p95={percentile(database, 0.95):.1f}ms")
    print(f"INFO: local API liveness p50={percentile(local_api, 0.50):.1f}ms p95={percentile(local_api, 0.95):.1f}ms")
    print(f"INFO: public HTTPS API p50={percentile(public_api, 0.50):.1f}ms p95={percentile(public_api, 0.95):.1f}ms")
    print(f"INFO: Delta India public GET p50={percentile(delta_public, 0.50):.1f}ms p95={percentile(delta_public, 0.95):.1f}ms")
    if max(map(percentile, (database, local_api, public_api, delta_public), (0.95,) * 4)) >= 1000:
        raise RuntimeError
    print("PASS: measured read-only network legs are below one second at p95")
    print("INFO: no webhook dispatch or order placement was attempted or authorized")


asyncio.run(main())
PY
then
  echo 'FAIL: Mumbai runtime latency verification failed; diagnostics suppressed'
  exit 1
fi
