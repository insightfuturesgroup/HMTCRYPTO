#!/usr/bin/env bash
set -euo pipefail

repo=/opt/hmt-crypto
config=/etc/hmt
manifest="$config/arm64-images.env"
previous_manifest=/run/hmt-previous-arm64-images.env
previous_sha_file=/run/hmt-deploy-previous-sha
previous_sha=$(cat "$previous_sha_file" 2>/dev/null || true)
completed=false
export DOCKER_CONFIG=/run/hmt-docker-auth

wait_for_public_health() {
  local attempt code
  # Caddy probes the recreated UI every 30s. Allow two probe intervals,
  # but never admit redirects, HTTP failures or an unbounded wait.
  for attempt in {1..30}; do
    if code=$(curl -fsS --max-time 3 --output /dev/null --write-out '%{http_code}' \
      https://crypto.helpmetrade.club/api/v1/health/live 2>/dev/null) \
      && [[ "$code" == 200 ]]; then
      return 0
    fi
    if (( attempt < 30 )); then sleep 2; fi
  done
  return 1
}

restore_checkout() {
  rm -rf "$DOCKER_CONFIG"
  if [[ "$completed" != true && "$previous_sha" =~ ^[0-9a-f]{40}$ ]]; then
    git -c "safe.directory=$repo" -C "$repo" checkout --detach --force "$previous_sha" \
      >/dev/null 2>&1 || true
  fi
}
trap restore_checkout EXIT

release_sha=${1:-}
api_image=${2:-}
worker_image=${3:-}
ui_image=${4:-}
image_pattern='^[0-9]{12}\.dkr\.ecr\.ap-south-1\.amazonaws\.com/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$'

[[ "$release_sha" =~ ^[0-9a-f]{40}$ ]] || { echo 'STOP: invalid release SHA'; exit 1; }
for image in "$api_image" "$worker_image" "$ui_image"; do
  [[ "$image" =~ $image_pattern ]] || { echo 'STOP: invalid digest-pinned image'; exit 1; }
done
[[ "${api_image%%/*}" == "${worker_image%%/*}" && "${api_image%%/*}" == "${ui_image%%/*}" ]] \
  || { echo 'STOP: image registries differ'; exit 1; }

cd "$repo"
git_safe=(git -c "safe.directory=$repo" -C "$repo")
[[ "$("${git_safe[@]}" rev-parse HEAD)" == "$release_sha" ]] \
  || { echo 'STOP: checkout does not match release SHA'; exit 1; }

preflight=$(python3 tools/ec2_release_preflight.py --config "$config" \
  --expected-commit "$release_sha" --skip-compose) \
  || { echo 'STOP: gate-preserving preflight failed'; exit 1; }
runtime_mode=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["runtimeMode"])' \
  <<<"$preflight")
[[ "$runtime_mode" == closed || "$runtime_mode" == active ]] \
  || { echo 'STOP: unsupported runtime mode'; exit 1; }
unset preflight

disk=$(df -P / | awk 'NR==2 {gsub(/%/,"",$5); print $5}')
(( disk <= 70 )) || { echo 'STOP: disk use above 70 percent'; exit 1; }
for file in "$config"/{compose,api,worker,migration}.env "$config/supabase-prod-ca.crt"; do
  [[ -f "$file" ]] || { echo 'STOP: protected configuration missing'; exit 1; }
done
api_env_before=$(sha256sum "$config/api.env" | awk '{print $1}')
worker_env_before=$(sha256sum "$config/worker.env" | awk '{print $1}')

install -d -o root -g root -m 0755 /etc/hmt/container-ca
install -o root -g root -m 0444 -T "$config/supabase-prod-ca.crt" /etc/hmt/container-ca/supabase-prod-ca.crt
install -d -o root -g root -m 0700 "$DOCKER_CONFIG"

registry=${api_image%%/*}
aws ecr get-login-password --region ap-south-1 \
  | docker login --username AWS --password-stdin "$registry" >/dev/null 2>&1 \
  || { echo 'STOP: ECR login failed'; exit 1; }
for image in "$api_image" "$worker_image" "$ui_image"; do
  docker pull --quiet "$image" >/dev/null || { echo 'STOP: immutable image pull failed'; exit 1; }
done

image_head=$(docker run --rm --entrypoint alembic "$api_image" heads 2>/dev/null \
  | awk 'NR==1 {print $1}')
[[ "$image_head" =~ ^[a-z0-9_]+$ ]] || { echo 'STOP: image migration head unavailable'; exit 1; }
migration_status='forward migration completed and database revision matches image head'
deployed_api_image=''
deployed_image_head=''
if [[ -f "$manifest" ]]; then
  deployed_api_image=$(awk -F= '$1 == "HMT_API_IMAGE" {sub(/^[^=]*=/, ""); print; exit}' \
    "$manifest")
  if [[ "$deployed_api_image" =~ $image_pattern ]]; then
    deployed_image_head=$(docker run --rm --entrypoint alembic \
      "$deployed_api_image" heads 2>/dev/null | awk 'NR==1 {print $1}') || true
  fi
fi

if [[ "$deployed_image_head" =~ ^[a-z0-9_]+$ \
  && "$deployed_image_head" == "$image_head" ]]; then
  migration_status='migration head unchanged; owner database connection not required'
else
  docker run --rm \
    --network host \
    --env-file "$config/migration.env" \
    -v /etc/hmt/container-ca/supabase-prod-ca.crt:/run/secrets/supabase-prod-ca.crt:ro \
    --entrypoint alembic "$api_image" upgrade head >/dev/null 2>&1 \
    || { echo 'STOP: forward migration failed; existing release remains active'; exit 1; }
  docker run --rm \
    --network host \
    --env-file "$config/migration.env" \
    -v /etc/hmt/container-ca/supabase-prod-ca.crt:/run/secrets/supabase-prod-ca.crt:ro \
    --entrypoint python "$api_image" \
    -m hmt_crypto.persistence.release_revision --expected "$image_head"
fi
unset deployed_api_image deployed_image_head image_head

if [[ -f "$manifest" ]]; then
  cp --preserve=mode,ownership,timestamps "$manifest" "$previous_manifest"
else
  rm -f "$previous_manifest"
fi
compose_base=(docker compose -f docker-compose.ec2.yml)
compose_ecr=(docker compose -f docker-compose.ec2.yml -f deploy/ec2/docker-compose.ecr.yml \
  --env-file "$config/compose.env" --env-file "$manifest")

rollback() {
  rc=$?
  trap - ERR
  echo 'FAIL: release health check failed; rolling back'
  if [[ "$previous_sha" =~ ^[0-9a-f]{40}$ ]]; then
    "${git_safe[@]}" checkout --detach --force "$previous_sha" >/dev/null 2>&1 || true
  fi
  if [[ -f "$previous_manifest" ]]; then
    install -o root -g root -m 0600 "$previous_manifest" "$manifest"
    "${compose_ecr[@]}" up -d --no-deps --no-build api worker private-worker ui \
      >/dev/null 2>&1 || true
  else
    rm -f "$manifest"
    "${compose_base[@]}" up -d --no-deps --no-build api worker private-worker ui \
      >/dev/null 2>&1 || true
  fi
  for _ in {1..30}; do
    docker compose -f "$repo/docker-compose.ec2.yml" ps --format json api 2>/dev/null \
      | grep -q healthy && break
    sleep 2
  done
  if docker compose -f "$repo/docker-compose.ec2.yml" ps --format json api 2>/dev/null \
    | grep -q healthy; then
    echo 'PASS: rollback restored the previous checkout and healthy images'
  else
    echo 'FAIL: rollback did not restore API health'
  fi
  exit "$rc"
}
trap rollback ERR

umask 077
manifest_tmp=$(mktemp "$config/.arm64-images.env.XXXXXX")
{
  printf 'HMT_RELEASE_SHA=%s\n' "$release_sha"
  printf 'HMT_API_IMAGE=%s\n' "$api_image"
  printf 'HMT_WORKER_IMAGE=%s\n' "$worker_image"
  printf 'HMT_UI_IMAGE=%s\n' "$ui_image"
} >"$manifest_tmp"
chown root:root "$manifest_tmp"
chmod 0600 "$manifest_tmp"
mv -f "$manifest_tmp" "$manifest"

"${compose_ecr[@]}" up -d --no-deps --no-build api
for _ in {1..30}; do
  "${compose_ecr[@]}" ps --format json api | grep -q healthy && break
  sleep 2
done
"${compose_ecr[@]}" ps --format json api | grep -q healthy
"${compose_ecr[@]}" exec -T api python -c \
  "import urllib.request; assert urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health/live', timeout=3).status == 200"
for service in worker private-worker ui; do
  "${compose_ecr[@]}" up -d --no-deps --no-build "$service"
done
wait_for_public_health

[[ "$(sha256sum "$config/api.env" | awk '{print $1}')" == "$api_env_before" ]]
[[ "$(sha256sum "$config/worker.env" | awk '{print $1}')" == "$worker_env_before" ]]
postflight=$(python3 tools/ec2_release_preflight.py --config "$config" \
  --expected-commit "$release_sha" --skip-compose)
post_mode=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["runtimeMode"])' \
  <<<"$postflight")
[[ "$post_mode" == "$runtime_mode" ]]
unset postflight api_env_before worker_env_before

trap - ERR
rm -f "$previous_manifest" "$previous_sha_file"
completed=true
echo "PASS: immutable digest release deployed; runtime mode preserved: $runtime_mode"
echo "PASS: $migration_status"
echo 'PASS: API internal and public HTTPS liveness returned 200'
