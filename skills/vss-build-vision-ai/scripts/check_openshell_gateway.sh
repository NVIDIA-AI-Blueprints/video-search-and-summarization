#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# A Compose teardown can remove the gateway as an orphan and sweep its volume.
set -euo pipefail
if [[ ${1:-} == -h || ${1:-} == --help ]]; then
  echo "Usage: bash check_openshell_gateway.sh COMPOSE_PROJECT_NAME"
  echo "Exit nonzero if the project's OpenShell gateway is occupied or cannot be verified."
  exit 0
fi

project="label=com.docker.compose.project=${1:?missing Compose project}"
state=$(docker ps -a --format '{{.State}}' --filter "$project" \
  --filter label=com.docker.compose.service=openshell-gateway)
if [[ -z $state ]]; then
  volume=$(docker volume ls -q --filter "$project" \
    --filter label=com.docker.compose.volume=openshell-data)
  [[ -n $volume ]] || exit 0
fi
if [[ $state != running ]]; then
  echo "Cannot verify a single running gateway for $1. Keep its state." >&2
  exit 1
fi

# OpenShell 0.1.6 reads the direct endpoint from the environment. Do not use
# the active registration, which can point to a different gateway.
repo=$(git rev-parse --show-toplevel)
set -a
source "$repo/deploy/docker/services/openshell/openshell.env"
set +a
unset OPENSHELL_GATEWAY
export PATH="$HOME/.local/share/openshell-$OPENSHELL_TAG/bin:$PATH"
page=$(openshell sandbox list --all-workspaces -o json)
# Accept exactly one complete empty page, including during pending deletion.
if ! jq -es '. == [{"sandboxes":[],"next_page_token":""}]' <<<"$page" >/dev/null; then
  echo "Cannot confirm an empty gateway. Inspect: openshell sandbox list --all-workspaces" >&2
  exit 1
fi
