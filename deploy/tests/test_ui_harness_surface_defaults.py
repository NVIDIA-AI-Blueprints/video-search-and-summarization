# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""UI agent surfaces follow the external harness adapter, and Smart Cities keeps its agent.

The developer profiles ship no in-stack agent, so the chat sidebar and the Search
tab (which sends its queries through the sidebar) default to the harness adapter
in both the Compose UI service and the Helm UI chart. An explicit setting still
wins. Smart Cities still runs vss-agent through its launchable, which merges the
smartcities overlay into dev-profile-alerts, so that merge must leave the agent
with real config paths and a visible chat sidebar.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parents[1]
UI_COMPOSE = DEPLOY / "docker/services/ui/compose.yml"
UI_CHART = DEPLOY / "helm/services/ui"
ALERTS_DIR = DEPLOY / "docker/developer-profiles/dev-profile-alerts"
SMARTCITIES_DIR = DEPLOY / "docker/industry-profiles/smartcities"
SMARTCITIES_NOTEBOOK = DEPLOY / "docker/scripts/deploy_smartcities_launchable.ipynb"
SURFACES = ("NEXT_PUBLIC_ENABLE_CHAT_SIDEBAR", "NEXT_PUBLIC_ENABLE_SEARCH_TAB")

# (adapter, explicit surface value, expected surface value)
CASES = [
    (None, None, "false"),
    ("false", None, "false"),
    ("true", None, "true"),
    ("true", "false", "false"),
    ("false", "true", "true"),
]


def _compose_surface(tmp_path: Path, name: str, adapter, explicit) -> str:
    compose = yaml.safe_load(UI_COMPOSE.read_text())
    (service,) = compose["services"].values()
    expression = service["environment"][name]
    model = {"services": {"ui": {"image": "test", "environment": {name: expression}}}}
    path = tmp_path / "compose.yml"
    path.write_text(yaml.safe_dump(model))
    env = {
        k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in os.environ
    }
    if adapter is not None:
        env["VSS_AGENT_ADAPTER_ENABLED"] = adapter
    if explicit is not None:
        env[name] = explicit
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
    return str(json.loads(rendered.stdout)["services"]["ui"]["environment"][name])


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker Compose is required")
@pytest.mark.parametrize("name", SURFACES)
@pytest.mark.parametrize(("adapter", "explicit", "expected"), CASES)
def test_compose_surface_follows_adapter(tmp_path, name, adapter, explicit, expected):
    assert _compose_surface(tmp_path, name, adapter, explicit) == expected


def _helm_surface(tmp_path: Path, name: str, adapter, explicit) -> str:
    values: dict = {"enabled": True}
    if adapter is not None:
        values["agentAdapter"] = {"enabled": adapter == "true"}
    if explicit is not None:
        values["envOverrides"] = [{"name": name, "value": explicit}]
    path = tmp_path / "values.yaml"
    path.write_text(yaml.safe_dump(values))
    rendered = subprocess.run(
        ["helm", "template", "surface", str(UI_CHART), "-f", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    for item in yaml.safe_load_all(rendered.stdout):
        if item and item.get("kind") == "Deployment":
            for container in item["spec"]["template"]["spec"]["containers"]:
                found = [e for e in container.get("env", []) if e["name"] == name]
                if found:
                    # The chart's static env list is overridden by name, so one entry remains.
                    assert len(found) == 1, found
                    return str(found[0]["value"])
    raise AssertionError(f"The UI chart did not render {name}")


@pytest.mark.skipif(shutil.which("helm") is None, reason="Helm is required")
@pytest.mark.parametrize("name", SURFACES)
@pytest.mark.parametrize(("adapter", "explicit", "expected"), CASES)
def test_helm_surface_follows_adapter(tmp_path, name, adapter, explicit, expected):
    assert _helm_surface(tmp_path, name, adapter, explicit) == expected


def _env_values(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if line.strip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
    return values


def _launchable_awk_program() -> str:
    notebook = json.loads(SMARTCITIES_NOTEBOOK.read_text())
    for cell in notebook["cells"]:
        source = "".join(cell.get("source", ""))
        if "awk_program = (" not in source:
            continue
        block = source.split("awk_program = (", 1)[1].split("\n)", 1)[0]
        # The program is a run of adjacent raw string literals.
        return ast.literal_eval(f"({block})")
    raise AssertionError("The Smart Cities launchable no longer defines awk_program")


@pytest.mark.skipif(
    shutil.which("gawk") is None, reason="The launchable's merge uses gawk's ARGIND"
)
def test_smartcities_launchable_merge_keeps_agent_config_and_chat(tmp_path):
    """Replay the launchable's env merge and rsync, then check what vss-agent gets."""
    program = _launchable_awk_program()
    alerts = tmp_path / "deploy/docker/developer-profiles/dev-profile-alerts"
    shutil.copytree(ALERTS_DIR, alerts)
    smartcities = tmp_path / "smartcities"
    shutil.copytree(SMARTCITIES_DIR, smartcities)
    for name in (".env", "overrides.env"):
        merged = subprocess.run(
            ["gawk", "-F=", program, str(smartcities / name), str(alerts / name)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        (smartcities / name).write_text(merged)
    shutil.copytree(smartcities, alerts, dirs_exist_ok=True)

    env = _env_values(alerts / ".env") | _env_values(alerts / "overrides.env")
    assert "vss-agent" in env["COMPOSE_PROFILES_CV"].split(",")
    for key in ("VSS_AGENT_CONFIG_FILE", "VSS_VA_MCP_CONFIG_FILE"):
        # The agent container mounts the repository at /vss-agent.
        relative = env[key].removeprefix("/vss-agent/")
        assert relative != env[key], f"{key}={env[key]!r} is not under /vss-agent"
        assert (tmp_path / relative).is_file(), (
            f"{key} names a missing file: {env[key]}"
        )
    template_dir = env["VSS_AGENT_TEMPLATE_PATH"].removeprefix("./")
    assert (tmp_path / template_dir / env["VSS_AGENT_TEMPLATE_NAME"]).is_file()
    assert env["NEXT_PUBLIC_ENABLE_CHAT_SIDEBAR"] == "true"
