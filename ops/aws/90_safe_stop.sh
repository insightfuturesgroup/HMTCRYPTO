#!/usr/bin/env bash
set -euo pipefail

cd /opt/hmt-crypto
compose=(sudo docker compose -f docker-compose.ec2.yml)

"${compose[@]}" exec -T api python -m hmt_crypto.api.safe_stop_probe
"${compose[@]}" stop caddy ui private-worker worker api redis
echo 'PASS: safe-stop probe passed and application containers stopped'
sudo shutdown -h now
