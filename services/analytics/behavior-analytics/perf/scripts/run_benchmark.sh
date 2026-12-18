#!/bin/bash
# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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
        --service behavior-analytics --entrypoint "$_runtime_entrypoint" -- "$@"
fi

source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

if [[ "${PERF_NATIVE_ONLY:-false}" != "true" ]]; then
    PERF_VENV_DIR="${PERF_VENV_DIR:-$PERF_DIR/setup/.venv}"
    PERF_VENV_DIR="$PERF_VENV_DIR" "$PERF_DIR/setup/setup_environment.sh"
    export PYTHONPATH="$PERF_DIR/benchmark${PYTHONPATH:+:$PYTHONPATH}"
    exec "$PERF_VENV_DIR/bin/python" \
        "$PERF_DIR/benchmark/core/vss_perf_benchmark.py" "$@"
fi

# Internal path used by the canonical entrypoint. It runs the service-native
# stages once, leaving result conversion and publication to the caller.
cleanup() {
    local exit_code=$?
    trap - EXIT INT TERM
    set +e
    collect_perf_diagnostics "$exit_code"
    local teardown_status=0
    "$PERF_DIR/scripts/teardown.sh" || teardown_status=$?
    if [[ "$teardown_status" -ne 0 ]]; then
        echo "[PERF] Teardown failed (exit $teardown_status)." >&2
        exit 2
    fi
    exit "$exit_code"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"$PERF_DIR/scripts/pre_flight.sh"
"$PERF_DIR/scripts/deploy.sh"
"$PERF_DIR/scripts/post_deploy.sh"
"$PERF_DIR/scripts/measure.sh"
