# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-invocation model-call identity supplied by the evaluation harness."""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}")


def relay_headers() -> dict[str, str]:
    """Return both Relay headers only when both harness identifiers are valid."""
    run = os.environ.get("VSS_RELAY_RUN", "")
    trial = os.environ.get("VSS_RELAY_TRIAL", "")
    if _ID.fullmatch(run) and _ID.fullmatch(trial):
        return {"X-Relay-Run": run, "X-Relay-Trial": trial}
    if "VSS_RELAY_RUN" in os.environ or "VSS_RELAY_TRIAL" in os.environ:
        logger.warning("VSS_RELAY_RUN and VSS_RELAY_TRIAL must both be valid; omitting Relay headers")
    return {}
