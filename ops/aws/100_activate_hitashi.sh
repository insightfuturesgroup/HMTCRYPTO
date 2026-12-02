#!/usr/bin/env bash
set -euo pipefail

repo=/opt/hmt-crypto
config=/etc/hmt
cd "$repo"

compose=(sudo docker compose -f docker-compose.ec2.yml)
if [[ -f "$config/arm64-images.env" ]]; then
  compose=(sudo docker compose -f docker-compose.ec2.yml -f deploy/ec2/docker-compose.ecr.yml
    --env-file "$config/compose.env" --env-file "$config/arm64-images.env")
fi

restart_runtime() {
  "${compose[@]}" up -d --no-deps --no-build api worker private-worker >/dev/null
  for _ in {1..30}; do
    "${compose[@]}" ps --format json api | grep -q healthy && break
    sleep 2
  done
  "${compose[@]}" ps --format json api | grep -q healthy
  "${compose[@]}" ps --format json worker | grep -q running
  "${compose[@]}" ps --format json private-worker | grep -q running
}

if [[ "${1:-}" == '--close' ]]; then
  sudo python3 ops/aws/live_runtime_config.py --config "$config" --close
  restart_runtime || { echo 'FAIL: closed runtime did not become healthy'; exit 1; }
  echo 'PASS: runtime writes and Live dispatch closed'
  exit 0
fi

[[ $# -eq 0 && -t 0 ]] || { echo 'STOP: interactive Session Manager required'; exit 1; }
read -r -p 'Reviewed full commit SHA: ' reviewed_sha
read -r -s -p 'Qualification SHA256 (hidden; from qualify-live PASS): ' qualification_sha
printf '\n'
[[ "$reviewed_sha" =~ ^[0-9a-f]{40}$ ]] || { echo 'STOP: invalid reviewed SHA'; exit 1; }
[[ "$qualification_sha" =~ ^[0-9a-f]{64}$ ]] || { echo 'STOP: invalid qualification digest'; exit 1; }
git_safe=(sudo git -c "safe.directory=$repo" -C "$repo")
[[ "$("${git_safe[@]}" rev-parse HEAD)" == "$reviewed_sha" ]] \
  || { echo 'STOP: checkout does not match reviewed SHA'; exit 1; }
"${git_safe[@]}" diff --quiet && "${git_safe[@]}" diff --cached --quiet \
  || { echo 'STOP: tracked checkout is not clean'; exit 1; }
read -r -p 'Type ACTIVATE HITASHI to continue: ' confirmation
[[ "$confirmation" == 'ACTIVATE HITASHI' ]] || { echo 'STOP: no runtime change made'; exit 1; }

sudo python3 ops/aws/live_runtime_config.py \
  --config "$config" --activate "$qualification_sha"
if ! restart_runtime; then
  sudo python3 ops/aws/live_runtime_config.py --config "$config" --close || true
  restart_runtime || true
  echo 'FAIL: activation health check failed; runtime returned to closed flags'
  exit 1
fi
unset qualification_sha confirmation
echo 'PASS: qualified runtime capability enabled; database gates remain closed'
echo 'NEXT: enable Hitashi account entries/exits, then global entries, in Administration'
echo 'EMERGENCY CLOSE: bash ops/aws/100_activate_hitashi.sh --close'
