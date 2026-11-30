#!/usr/bin/env bash
set -euo pipefail
image=${1:?test image required}
pids=()
(
  docker run --rm --network none "$image" python -m ruff format --check .
  docker run --rm --network none "$image" python -m ruff check .
) &
pids+=("$!")
docker run --rm --network none "$image" python -m mypy src &
pids+=("$!")
docker run --rm --network none "$image" python -m pytest -q -rs \
  tests/unit/test_ci_lint_policy.py tests/unit/test_phase33_function_acl.py \
  tests/unit/test_migration_history.py tests/unit/test_phase32_restrict_foreign_keys.py \
  tests/unit/test_ci_migration_ca_scope.py &
pids+=("$!")
status=0
for pid in "${pids[@]}"; do
  if wait "$pid"; then
    :
  else
    status=1
  fi
done
exit "$status"
