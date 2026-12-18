#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0

# The outer stdlib bridge registers disposable state before setup/deployment.
# Re-entry (including native analytics stages) retains the same registration.
_runtime_entrypoint="$(readlink -f -- "${BASH_SOURCE[0]}")"
if [[ "${PERF_RUNTIME_ACTIVE:-}" != "$_runtime_entrypoint" && " $* " != *" --help "* && " $* " != *" -h "* ]]; then
    _runtime_repo="$(dirname "$_runtime_entrypoint")"
    while [[ ! -f "$_runtime_repo/libs/vss-perf-tools/runtime_session.py" ]]; do
        [[ "$_runtime_repo" != / ]] || { echo 'Shared perf runtime tools missing' >&2; exit 1; }
        _runtime_repo="$(dirname "$_runtime_repo")"
    done
    exec python3 "$_runtime_repo/libs/vss-perf-tools/runtime_session.py" \
        --service alerts-verification --entrypoint "$_runtime_entrypoint" -- "$@"
fi
set -euo pipefail
perf_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PERF_VENV_DIR="${PERF_VENV_DIR:-$perf_root/setup/.venv}"
"$perf_root/setup/setup_environment.sh"
exec "$PERF_VENV_DIR/bin/python" "$perf_root/benchmark/core/vss_perf_benchmark.py" "$@"
