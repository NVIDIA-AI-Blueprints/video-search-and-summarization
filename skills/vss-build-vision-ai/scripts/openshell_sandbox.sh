#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

# OpenShell 0.1.6 deletes by name. Never adopt the current occupant's ID.
set -euo pipefail
case ${1:-} in
  -h|--help)
    echo "Usage: bash openshell_sandbox.sh free NAME | {verify|delete|wait} NAME ID"
    exit 0 ;;
  free|verify|delete|wait) ;;
  *) exit 1 ;;
esac
action=$1
name=${2:?missing sandbox name}
[[ $name =~ ^[a-z0-9]+(-[a-z0-9]+)*$ && ${#name} -le 19 ]] || exit 1
if [[ $action != free ]]; then
  id=${3:?missing sandbox ID from successful creation}
fi

set -a
source "$(dirname "$0")/../../../deploy/docker/services/openshell/openshell.env"
set +a
export PATH="$HOME/.local/share/openshell-$OPENSHELL_TAG/bin:$PATH"
export OPENSHELL_WORKSPACE=default
unset OPENSHELL_GATEWAY

current_id() {
  local page
  page=$(openshell sandbox list -o json) || return 1
  jq -ers --arg name "$name" '
    select(length == 1) | .[0] |
    select(.next_page_token == "" and (.sandboxes | type == "array")) |
    .sandboxes | select(all(.[]; .workspace == "default" and
      (.name | type == "string" and length > 0) and (.id | type == "string" and length > 0))) |
    map(select(.name == $name)) | select(length <= 1) | .[0].id // ""
  ' <<<"$page"
}

current=$(current_id)
case $action in
  free) [[ -z $current ]] ;;
  verify|delete)
    if [[ $action == delete && -z $current ]]; then
      exit 0  # Already absent on a complete page. Do not stop another forward.
    fi
    if [[ $current != "$id" ]]; then
      echo "Cannot verify ownership of $name. Stop and inspect the gateway." >&2
      exit 1
    fi
    if [[ $action == delete ]]; then
      openshell forward stop 8642 "$name" 2>/dev/null || true
      current=$(current_id)
      [[ $current == "$id" ]] || exit 1
      openshell sandbox delete "$name"
    fi ;;
  wait)
    for ((i=0; i<30; i++)); do
      [[ $current != "$id" ]] && exit 0
      sleep 1
      current=$(current_id)
    done
    if [[ $current == "$id" ]]; then
      echo "Deletion pending for $name ($id). Retry only the wait command." >&2
      exit 1
    fi ;;
  *) exit 1 ;;
esac
