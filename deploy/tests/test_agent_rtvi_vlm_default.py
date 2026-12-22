# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""RTVI_VLM_BASE_URL keeps its default on empty overrides and honors nonempty overrides."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[1]
DEFAULT_RTVI_VLM_BASE_URL = "http://rtvi-vlm:8000"


def _agent_rtvi_vlm_expression() -> str:
    compose = yaml.safe_load((DEPLOY / "docker/services/agent/compose.yml").read_text())
    return str(compose["services"]["vss-agent"]["environment"]["RTVI_VLM_BASE_URL"])


def _minimal_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "DOCKER_CONFIG")
        if key in os.environ
    }
    if extra:
        env.update(extra)
    return env


def test_agent_compose_fallback_matches_rtvi_env() -> None:
    rtvi_env_lines = (DEPLOY / "docker/services/rtvi/rtvi.env").read_text().splitlines()
    assert f"RTVI_VLM_BASE_URL={DEFAULT_RTVI_VLM_BASE_URL}" in rtvi_env_lines

    services_compose = yaml.safe_load(
        (DEPLOY / "docker/services/compose.yml").read_text()
    )
    agent_include = next(
        entry
        for entry in services_compose["include"]
        if entry["path"] == "./agent/compose.yml"
    )
    assert any(
        path.endswith("/services/rtvi/rtvi.env") for path in agent_include["env_file"]
    )

    assert (
        _agent_rtvi_vlm_expression()
        == f"${{RTVI_VLM_BASE_URL:-{DEFAULT_RTVI_VLM_BASE_URL}}}"
    )


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose is required")
@pytest.mark.parametrize("provided", [None, "", "http://custom-rtvi-vlm:9000"])
def test_compose_rtvi_vlm_fallback_and_override(
    tmp_path: Path, provided: str | None
) -> None:
    model = {
        "services": {
            "agent": {
                "image": "test",
                "environment": {"RTVI_VLM_BASE_URL": _agent_rtvi_vlm_expression()},
            }
        }
    }
    path = tmp_path / "compose.yml"
    path.write_text(yaml.safe_dump(model))
    env = _minimal_env(
        {"RTVI_VLM_BASE_URL": provided} if provided is not None else None
    )
    rendered = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            "/dev/null",
            "-f",
            str(path),
            "config",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    agent = json.loads(rendered.stdout)["services"]["agent"]
    assert agent["environment"]["RTVI_VLM_BASE_URL"] == (
        provided or DEFAULT_RTVI_VLM_BASE_URL
    )


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose is required")
@pytest.mark.parametrize("provided", [None, "", "http://custom-rtvi-vlm:9000"])
def test_compose_include_rtvi_env_handles_empty_and_nonempty_override(
    tmp_path: Path,
    provided: str | None,
) -> None:
    agent_model = {
        "services": {
            "agent": {
                "image": "test",
                "environment": {"RTVI_VLM_BASE_URL": _agent_rtvi_vlm_expression()},
            }
        }
    }
    (tmp_path / "agent.yml").write_text(yaml.safe_dump(agent_model))
    root_model = {
        "include": [
            {
                "path": "./agent.yml",
                "env_file": [str(DEPLOY / "docker/services/rtvi/rtvi.env")],
            }
        ]
    }
    root_path = tmp_path / "compose.yml"
    root_path.write_text(yaml.safe_dump(root_model))

    command = ["docker", "compose"]
    if provided is not None:
        override_env = tmp_path / "override.env"
        override_env.write_text(f"RTVI_VLM_BASE_URL={provided}\n")
        command.extend(["--env-file", str(override_env)])
    command.extend(["-f", str(root_path), "config", "--format", "json"])

    rendered = subprocess.run(
        command,
        cwd=tmp_path,
        env=_minimal_env(),
        check=True,
        capture_output=True,
        text=True,
    )
    agent = json.loads(rendered.stdout)["services"]["agent"]
    assert agent["environment"]["RTVI_VLM_BASE_URL"] == (
        provided or DEFAULT_RTVI_VLM_BASE_URL
    )
