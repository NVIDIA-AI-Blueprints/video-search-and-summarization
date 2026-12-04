# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Per-invocation model-call identity supplied by the evaluation harness."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping

_ID = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}")


def relay_headers(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return both Relay headers only when both harness identifiers are valid."""
    source = os.environ if env is None else env
    run = source.get("VSS_RELAY_RUN", "")
    trial = source.get("VSS_RELAY_TRIAL", "")
    if _ID.fullmatch(run) and _ID.fullmatch(trial):
        return {"X-Relay-Run": run, "X-Relay-Trial": trial}
    return {}
