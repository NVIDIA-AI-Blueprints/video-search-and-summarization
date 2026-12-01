# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Opt-in request-local headers for model-call tracing."""

import os
import re
from dataclasses import replace

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}")
_HEADER_NAME = re.compile(r"[a-z0-9!#$%&'*+.^_`|~-]+")
_BLOCKED = frozenset({"authorization", "cookie", "host", "proxy-authorization", "set-cookie"})


def forwarded_headers(headers, env=None):
    """Select safe allowlisted headers, without retaining request-global state."""
    source = os.environ if env is None else env
    allowed = {
        name
        for item in source.get("VIA_VLM_FORWARD_HEADERS", "").split(",")
        if (name := item.strip().lower())
        and _HEADER_NAME.fullmatch(name)
        and name not in _BLOCKED
        and not name.startswith("content-")
    }
    selected = {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in allowed and isinstance(value, str) and _ID.fullmatch(value)
    }
    if not all(name in selected for name in ("x-relay-run", "x-relay-trial")):
        selected.pop("x-relay-run", None)
        selected.pop("x-relay-trial", None)
    return selected or None


def batch_generation_config(request_params):
    """Never attribute a mixed-identity batch to its first request."""
    first = request_params[0].vlm_generation_config
    identity = first.forward_headers if first else None
    for params in request_params[1:]:
        config = params.vlm_generation_config if params else None
        if (config.forward_headers if config else None) != identity:
            return replace(first, forward_headers=None) if first else None
    return first
