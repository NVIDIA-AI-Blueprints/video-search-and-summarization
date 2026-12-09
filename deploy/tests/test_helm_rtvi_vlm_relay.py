# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Render RT-VLM chart, standalone and profile values to check Relay envOverrides."""

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

HELM_DIR = Path(__file__).resolve().parents[1] / "helm"
CHART = HELM_DIR / "services/rtvi/charts/rtvi-vlm"
VALUES = [
    CHART / "values.yaml",
    CHART / "overrides_rtvi_vlm.yaml",
    *(
        HELM_DIR / f"developer-profiles/dev-profile-{name}/values.yaml"
        for name in ("base", "lvs", "search")
    ),
    HELM_DIR / "developer-profiles/dev-profile-search/values-build-endpoint.yaml",
]


@pytest.mark.skipif(not shutil.which("helm"), reason="helm is required to render the chart")
@pytest.mark.parametrize("path", VALUES, ids=[str(path.relative_to(HELM_DIR)) for path in VALUES])
@pytest.mark.parametrize("enabled", [False, True])
def test_relay_env_override_reaches_rtvlm_container(path, enabled, tmp_path):
    values = yaml.safe_load(path.read_text())
    if path.parent != CHART:
        values = values["rtvi"]["vss-rtvi-vlm"]
    if enabled:
        values.setdefault("envOverrides", {})["VIA_VLM_FORWARD_HEADERS"] = (
            "x-relay-run,x-relay-trial"
        )
    config = tmp_path / "values.yaml"
    config.write_text(yaml.safe_dump(values))
    result = subprocess.run(
        [
            "helm",
            "template",
            "relay-test",
            str(CHART),
            "-f",
            str(config),
            "--set",
            "enabled=true",
            "--set",
            "global.ngcApiSecret.name=ngc-secret",
            "--set",
            "global.ngcApiSecret.key=NGC_API_KEY",
            "--show-only",
            "templates/deployment.yaml",
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    deployment = next(
        doc for doc in yaml.safe_load_all(result.stdout) if doc and doc.get("kind") == "Deployment"
    )
    container = next(
        item
        for item in deployment["spec"]["template"]["spec"]["containers"]
        if item["name"] == "vss-rtvi-vlm"
    )
    entries = [item for item in container["env"] if item["name"] == "VIA_VLM_FORWARD_HEADERS"]
    assert entries == [
        {"name": "VIA_VLM_FORWARD_HEADERS", "value": "x-relay-run,x-relay-trial" if enabled else ""}
    ]
