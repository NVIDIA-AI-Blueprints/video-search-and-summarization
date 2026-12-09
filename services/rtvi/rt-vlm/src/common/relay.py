# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Opt-in request-local headers for model-call tracing."""

import os
import re

from common.logger import logger

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}")
_RELAY_HEADERS = ("x-relay-run", "x-relay-trial")
_invalid_setting_warning_logged = False


def forwarded_headers(headers, env=None):
    """Forward only the validated Relay pair when both names are enabled."""
    global _invalid_setting_warning_logged
    source = os.environ if env is None else env
    setting = source.get("VIA_VLM_FORWARD_HEADERS", "")
    enabled = {name.strip().lower() for name in setting.split(",")}
    if not all(name in enabled for name in _RELAY_HEADERS):
        if setting.strip() and not _invalid_setting_warning_logged:
            logger.warning("VIA_VLM_FORWARD_HEADERS must enable both x-relay-run and x-relay-trial")
            _invalid_setting_warning_logged = True
        return None
    incoming = {name.lower(): value for name, value in headers.items()}
    pair = {name: incoming.get(name) for name in _RELAY_HEADERS}
    if not all(isinstance(value, str) and _ID.fullmatch(value) for value in pair.values()):
        return None
    return pair
