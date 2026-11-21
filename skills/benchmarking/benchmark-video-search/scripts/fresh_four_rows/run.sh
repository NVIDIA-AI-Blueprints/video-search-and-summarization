#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
set -euo pipefail

action=${1:?usage: run.sh prepare|gallery|qualify|run|score [row]}
shift
harness_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
: "${VSS_RUN:?set VSS_RUN to the fresh run directory}"
: "${VSS_PYTHON:?set VSS_PYTHON to the VSS SDK environment Python}"
export PYTHONPATH="$harness_dir/..${PYTHONPATH:+:$PYTHONPATH}"
config=${VSS_EVAL_CONFIG:-$harness_dir/run-config.json}
gt=${VSS_GT:-$VSS_RUN/queries_gt.json}
queries="$VSS_RUN/queries.json"
gallery="$VSS_RUN/gallery"
results="$VSS_RUN/results"

case "$action" in
  prepare)
    mkdir -p "$VSS_RUN"
    "$VSS_PYTHON" -m fresh_four_rows.score prepare --gt "$gt" --queries "$queries"
    ;;
  gallery)
    "$VSS_PYTHON" -m fresh_four_rows.gallery --es "${VSS_ES:?set VSS_ES to the SDK Elasticsearch endpoint}" \
      --ingestion "${VSS_INGESTION:?set VSS_INGESTION to the completed fresh ingestion manifest}" --output "$gallery"
    ;;
  qualify|run)
    : "${VSS_SDK_REPO:?set VSS_SDK_REPO to the clean committed VSS SDK checkout}"
    : "${VSS_CONFIG_HOME:?set VSS_CONFIG_HOME to the fresh deployment CLI config directory}"
    git -C "$VSS_SDK_REPO" diff --quiet HEAD -- libs/vss/core/src libs/vss/cli/src
    row=()
    if (($#)); then row=(--row "$1"); fi
    "$VSS_PYTHON" -u -c 'import runpy; runpy.run_module("fresh_four_rows.evaluate", run_name="__main__", alter_sys=True)' "$action" --config "$config" --queries "$queries" \
      --gallery "$gallery" --out "$results" --sdk-repo "$VSS_SDK_REPO" "${row[@]}"
    ;;
  score)
    row=()
    if (($#)); then row=(--row "$1"); fi
    "$VSS_PYTHON" -m fresh_four_rows.score score --gt "$gt" --queries "$queries" \
      --gallery "$gallery/gallery.json" --out "$results" "${row[@]}"
    ;;
  *) printf 'Unknown action: %s\n' "$action" >&2; exit 2 ;;
esac
