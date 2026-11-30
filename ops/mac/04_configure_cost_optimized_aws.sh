#!/usr/bin/env bash
set -euo pipefail
repo_root=$(git rev-parse --show-toplevel)
python_bin=${HMT_PYTHON_BIN:-"$HOME/hmt-venv-3.13.10/bin/python"}
[[ -x "$python_bin" ]] || { echo 'STOP: Python 3.13.10 venv unavailable'; exit 1; }
cd "$repo_root"
exec "$python_bin" tools/ops_configure_cost_optimized_aws.py "$@"
