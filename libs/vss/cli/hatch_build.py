# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pin ``nvidia-vss-core`` to this build's own version.

``core`` and ``cli`` release in lockstep, and the version is derived from git
tags at build time, so it cannot be written statically in ``pyproject.toml``.
Without the pin, a published ``nvidia-vss-cli`` would accept any ``nvidia-vss-core``.
"""

from __future__ import annotations

from hatchling.metadata.plugin.interface import MetadataHookInterface


class PinCoreMetadataHook(MetadataHookInterface):
    PLUGIN_NAME = "custom"

    def update(self, metadata: dict) -> None:
        metadata["dependencies"] = [
            f"nvidia-vss-core=={metadata['version']}",
            "click>=8.1",
        ]
