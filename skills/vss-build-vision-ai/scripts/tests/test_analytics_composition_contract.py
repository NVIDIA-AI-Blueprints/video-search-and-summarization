# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Composition regression for host-CLI analytics service ownership."""

import json
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

SKILLS_ROOT = Path(__file__).resolve().parents[3]
REPOSITORY = SKILLS_ROOT.parent
BUILD_SKILL = SKILLS_ROOT / "vss-build-vision-ai"
QUERY_SKILL = SKILLS_ROOT / "operations" / "vss-query-analytics"
SCRIPTS = BUILD_SKILL / "scripts"
ALERTS_PROFILE = REPOSITORY / "deploy/docker/developer-profiles/dev-profile-alerts"
BASE_PROFILE = REPOSITORY / "deploy/docker/developer-profiles/dev-profile-base"
# In-container path of a shipped VA-MCP config, for builds that request the server.
WAREHOUSE_VA_MCP_CONFIG = (
    PurePosixPath("/vss-agent/deploy/docker/industry-profiles/warehouse-operations")
    / "vss-agent/configs/va_mcp_server_config.yml"
)


def _docker_compose_available() -> bool:
    docker = shutil.which("docker")
    if docker is None:
        return False
    return (
        subprocess.run(
            [docker, "compose", "version"],
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


requires_docker_compose = pytest.mark.skipif(
    not _docker_compose_available(),
    reason="docker compose is required for resolved composition tests",
)

sys.path.insert(0, str(SCRIPTS))
from resolve_service_graph import (
    UnexpectedHarnessDeltaError,
    analytics_readiness_targets,
    resolve_service_profiles,
    validate_harness_only_delta,
)


def _env_value(path: Path, key: str) -> str:
    prefix = f"{key}="
    for line in path.read_text().splitlines():
        if line.startswith(prefix):
            return line.removeprefix(prefix).strip("'\"")
    raise AssertionError(f"{key} is not defined in {path}")


def _alerts_profiles(mode: str = "CV") -> tuple[str, ...]:
    overrides = ALERTS_PROFILE / "overrides.env"
    value = _env_value(overrides, f"COMPOSE_PROFILES_{mode}")
    value = value.replace("${LLM_MODE}", _env_value(overrides, "LLM_MODE"))
    value = value.replace(
        "${LLM_NAME_SLUG}",
        _env_value(overrides, "LLM_NAME_SLUG"),
    )
    return tuple(value.split(","))


def _llm_key(profile: Path) -> str:
    overrides = profile / "overrides.env"
    mode = _env_value(overrides, "LLM_MODE")
    return f"llm_{mode}_{_env_value(overrides, 'LLM_NAME_SLUG')}"


def _base_profiles() -> tuple[str, ...]:
    overrides = BASE_PROFILE / "overrides.env"
    value = _env_value(overrides, "COMPOSE_PROFILES")
    value = value.replace("${LLM_MODE}", _env_value(overrides, "LLM_MODE"))
    value = value.replace(
        "${LLM_NAME_SLUG}",
        _env_value(overrides, "LLM_NAME_SLUG"),
    )
    return tuple(value.split(","))


def _compose_config(
    tmp_path: Path,
    profiles: tuple[str, ...],
    foundation_profile: Path = ALERTS_PROFILE,
    extra_env: tuple[str, ...] = (),
) -> dict:
    override = tmp_path / "override.env"
    override.write_text(
        "\n".join(
            (
                f"COMPOSE_PROFILES={','.join(profiles)}",
                f"VSS_APPS_DIR={REPOSITORY / 'deploy/docker'}",
                f"VSS_DATA_DIR={tmp_path / 'data'}",
                "HOST_IP=127.0.0.1",
                *extra_env,
            )
        )
        + "\n"
    )
    command = [
        "docker",
        "compose",
        "--env-file",
        str(REPOSITORY / "deploy/docker/containers.env"),
        "--env-file",
        str(foundation_profile / ".env"),
        "--env-file",
        str(foundation_profile / "overrides.env"),
        "--env-file",
        str(override),
        "-f",
        str(REPOSITORY / "deploy/docker/compose.yml"),
        "config",
        "--format",
        "json",
    ]
    result = subprocess.run(
        command,
        cwd=REPOSITORY,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("mode", ("CV", "VLM"))
def test_stock_alerts_ships_no_in_stack_agent(mode: str) -> None:
    # The developer profiles leave the agent to an external harness, so neither
    # the agent nor the peers only it used ship in the stock lists.
    profiles = _alerts_profiles(mode)
    assert {"vss-agent", "vss-va-mcp", "phoenix"}.isdisjoint(profiles)
    assert not any(profile.startswith("llm_") for profile in profiles)


def test_host_cli_honors_explicit_legacy_mcp_delta() -> None:
    profiles = resolve_service_profiles(
        ("alert-bridge", "vss-agent", "vss-va-mcp"),
        requested_profiles=("vss-va-mcp",),
        host_cli=True,
    )
    assert profiles == ("alert-bridge", "vss-va-mcp")


def test_stock_base_is_already_harness_only() -> None:
    # base ships without the agent, phoenix (its trace sink) and the llm_* key (its
    # LLM), so the host-CLI rules have nothing left to remove.
    foundation = _base_profiles()
    profiles = resolve_service_profiles(foundation, host_cli=True)

    validate_harness_only_delta(foundation, profiles)
    assert profiles == foundation
    assert {"vss-agent", "phoenix"}.isdisjoint(foundation)
    assert {
        "vss-ui",
        "vss-haproxy-ingress",
        "redis",
        "centralizedb",
        "vst-ingress",
        "sensor-ms",
        "streamprocessing-ms",
        "rtvi-vlm",
    } <= set(profiles)
    assert not any(profile.startswith("llm_") for profile in profiles)


def test_llm_peer_stays_while_a_consumer_is_enabled() -> None:
    # lvs-server calls the LLM (LVS_LLM_*); alert-bridge does not (its URL rewriting
    # keys on VLM_MODE). A Foundation that still carries the in-stack agent and its
    # LLM (an industry profile, say) drops the NIM with the agent unless LVS stays.
    llm_key = _llm_key(ALERTS_PROFILE)
    legacy = (*_alerts_profiles(), "vss-agent", "phoenix", llm_key)
    alerts = resolve_service_profiles(legacy, host_cli=True)
    assert not any(p.startswith("llm_") for p in alerts)
    with_lvs = resolve_service_profiles(
        legacy, requested_profiles=("lvs-server",), host_cli=True
    )
    assert llm_key in with_lvs


def test_explicitly_requested_llm_peer_is_kept() -> None:
    # A harness pointed at the build's own NIM (route (a)) names the key.
    foundation = _base_profiles()
    llm_key = _llm_key(BASE_PROFILE)
    profiles = resolve_service_profiles(
        foundation, requested_profiles=(llm_key,), host_cli=True
    )
    assert llm_key in profiles and "phoenix" not in profiles
    validate_harness_only_delta(foundation, profiles, requested_profiles=(llm_key,))


def test_harness_only_validation_rejects_unrequested_pruning() -> None:
    foundation = _base_profiles()
    over_pruned = resolve_service_profiles(
        foundation,
        excluded_profiles=(
            "vss-ui",
            "phoenix",
            "vss-haproxy-ingress",
            "redis",
        ),
        host_cli=True,
    )

    with pytest.raises(
        UnexpectedHarnessDeltaError,
        match="unexpected removals: redis, vss-haproxy-ingress, vss-ui",
    ):
        validate_harness_only_delta(foundation, over_pruned)


def _run_resolve_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "resolve_service_graph.py"), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_harness_only_cli_rejects_unrequested_pruning() -> None:
    foundation = ",".join(_base_profiles())
    over_pruned = ",".join(
        resolve_service_profiles(
            _base_profiles(),
            excluded_profiles=("vss-ui", "phoenix"),
            host_cli=True,
        )
    )

    completed = _run_resolve_cli("--foundation", foundation, "--final", over_pruned)
    assert completed.returncode == 1
    assert "unexpected removals" in completed.stderr


def test_harness_only_cli_accepts_host_cli_delta() -> None:
    foundation = _base_profiles()
    final = resolve_service_profiles(foundation, host_cli=True)

    completed = _run_resolve_cli(
        "--foundation",
        ",".join(foundation),
        "--final",
        ",".join(final),
        "--requested",
        "",
    )
    assert completed.returncode == 0


def test_harness_only_cli_keeps_explicitly_requested_va_mcp() -> None:
    foundation = ("alert-bridge", "vss-agent", "vss-va-mcp")
    final = resolve_service_profiles(
        foundation,
        requested_profiles=("vss-va-mcp",),
        host_cli=True,
    )
    args = (
        "--foundation",
        ",".join(foundation),
        "--final",
        ",".join(final),
    )

    without_requested = _run_resolve_cli(*args)
    assert without_requested.returncode == 1
    assert "unexpected additions: vss-va-mcp" in without_requested.stderr

    with_requested = _run_resolve_cli(*args, "--requested", "vss-va-mcp")
    assert with_requested.returncode == 0


def test_harness_only_cli_requires_profile_lists() -> None:
    completed = _run_resolve_cli()
    assert completed.returncode != 0


def test_explicit_headless_capability_removals_remain_allowed() -> None:
    foundation = _base_profiles()
    profiles = resolve_service_profiles(
        foundation,
        excluded_profiles=("vss-ui", "phoenix", "vss-haproxy-ingress"),
        host_cli=True,
    )

    assert {"vss-agent", "vss-ui", "phoenix", "vss-haproxy-ingress"}.isdisjoint(
        profiles
    )
    assert {
        "redis",
        "centralizedb",
        "vst-ingress",
        "sensor-ms",
        "streamprocessing-ms",
        "rtvi-vlm",
    } <= set(profiles)


def test_active_build_flow_guards_harness_only_deltas() -> None:
    skill = (BUILD_SKILL / "SKILL.md").read_text()
    composition = (BUILD_SKILL / "references/composition.md").read_text()
    agent_owner = (BUILD_SKILL / "references/services/agent.md").read_text()
    step_five = skill[skill.index("5. Determine the effective service set.") :]
    step_five = step_five[: step_five.index("6. Before writing delta artifacts")]
    step_seven = skill[skill.index("7. For every stock or delta build") :]
    step_seven = step_seven[: step_seven.index("8. Generate `resolved.yml`")]
    command = (
        'uv run "$REPO/skills/vss-build-vision-ai/scripts/resolve_service_graph.py"'
    )

    assert "Harness-only invariant" in step_five
    assert "ADDED_PROFILES=∅" in step_five
    assert "REMOVED_PROFILES" in step_five
    assert command in step_five
    assert '--foundation "$FOUNDATION_PROFILES"' in step_five
    assert '--final "$FINAL_PROFILES"' in step_five
    assert "REQUESTED_PROFILES=" in step_five
    assert '--requested "${REQUESTED_PROFILES:-}"' in step_five
    assert command in step_seven
    assert '--foundation "$FOUNDATION_PROFILES"' in step_seven
    assert "sed -n 's/^COMPOSE_PROFILES=//p'" in step_seven
    assert '--requested "${REQUESTED_PROFILES:-}"' in step_seven
    assert command in composition
    assert '--foundation "$FOUNDATION_PROFILES"' in composition
    assert '--final "$FINAL_PROFILES"' in composition
    assert '--requested "${REQUESTED_PROFILES:-}"' in composition
    assert "bypass generic forward-closure/unused-service pruning" in step_five
    assert "harness-only build bypasses owner pruning" in agent_owner
    assert "preserve the Foundation as it is" in agent_owner
    assert "the developer profiles ship no `phoenix`" in agent_owner


@requires_docker_compose
def test_base_harness_only_compose_keeps_foundation_services(tmp_path: Path) -> None:
    profiles = resolve_service_profiles(_base_profiles(), host_cli=True)
    document = _compose_config(tmp_path, profiles, BASE_PROFILE)
    services = set(document["services"])

    assert {"vss-agent", "phoenix"}.isdisjoint(services)
    assert not any("nemotron" in name for name in services)
    assert {
        "vss-ui",
        "vss-haproxy-ingress",
        "redis",
        "centralizedb",
        "vst-ingress",
        "sensor-ms",
        "streamprocessing-ms",
        "rtvi-vlm",
    } <= services


@requires_docker_compose
def test_stock_alerts_compose_has_no_agent_or_va_mcp(tmp_path: Path) -> None:
    document = _compose_config(tmp_path, _alerts_profiles())
    services = set(document["services"])
    assert {"vss-agent", "vss-va-mcp", "phoenix"}.isdisjoint(services)
    assert not any("nemotron" in name for name in services)


@requires_docker_compose
def test_nemoclaw_alerts_lvs_resolves_without_agent_or_va_mcp(
    tmp_path: Path,
) -> None:
    # lvs-server needs the LLM, which the alerts Foundation no longer ships, so
    # the build requests the llm_* key with it.
    profiles = resolve_service_profiles(
        _alerts_profiles(),
        requested_profiles=("lvs-server", _llm_key(ALERTS_PROFILE)),
        host_cli=True,
    )
    document = _compose_config(tmp_path, profiles)
    services = set(document["services"])

    assert {
        "alert-bridge",
        "vss-video-analytics-api",
        "lvs-server",
        "rtvi-vlm",
        "elasticsearch",
        "kafka",
        "redis",
        "centralizedb",
        "vst-ingress",
        "sensor-ms",
        "streamprocessing-ms",
        "vss-ui",
        "vss-haproxy-ingress",
    } <= services
    # lvs-server consumes the LLM, so the NIM stays; phoenix leaves with the agent.
    assert any("nemotron-3.5-lightning-30b-a3b" in name for name in services)
    assert {"vss-agent", "vss-va-mcp", "phoenix"}.isdisjoint(services)
    assert "VSS_VA_MCP_CONFIG_FILE" not in json.dumps(document)

    targets = analytics_readiness_targets(services)
    assert {target.service for target in targets} == {
        "alert-bridge",
        "vss-video-analytics-api",
    }
    assert all("9901" not in target.url for target in targets)


@requires_docker_compose
def test_explicit_legacy_mcp_selection_remains_available(tmp_path: Path) -> None:
    profiles = resolve_service_profiles(
        _alerts_profiles(),
        requested_profiles=("vss-va-mcp",),
        host_cli=True,
    )
    # The alerts profile no longer ships a VA-MCP config, so a build that asks for
    # the legacy server supplies one (the SOP report path stages its own).
    document = _compose_config(
        tmp_path,
        profiles,
        extra_env=(f"VSS_VA_MCP_CONFIG_FILE={WAREHOUSE_VA_MCP_CONFIG}",),
    )
    services = set(document["services"])

    assert "vss-va-mcp" in services
    assert "vss-agent" not in services
    assert document["services"]["vss-va-mcp"]["command"][0:4] == [
        "mcp",
        "serve",
        "--config_file",
        str(WAREHOUSE_VA_MCP_CONFIG),
    ]
    assert any(
        target.service == "vss-va-mcp" and "9901" in target.url
        for target in analytics_readiness_targets(services)
    )


def test_query_skill_uses_cli_without_legacy_endpoint_commands() -> None:
    skill = (QUERY_SKILL / "SKILL.md").read_text()

    assert "vss analytics incidents" in skill
    assert "vss analytics sensors" in skill
    assert "vss vios list" in skill
    for forbidden in ("9901", "/va-mcp", "VA_MCP_URL", "method=initialize"):
        assert forbidden not in skill


def test_nemoclaw_workspace_and_eval_adapter_route_to_cli() -> None:
    paths = [
        REPOSITORY / ".openclaw/workspace/AGENTS.md",
        REPOSITORY / ".openclaw/workspace/_nemoclaw/AGENTS.md",
        REPOSITORY / ".github/skill-eval/adapters/vss-query-analytics/generate.py",
    ]
    for path in paths:
        content = path.read_text()
        assert "vss-query-analytics" in content
        assert "vss analytics" in content
        for forbidden in ("http://${HOST_IP:-localhost}:9901/mcp", "method=initialize"):
            assert forbidden not in content


def test_incident_report_mode_b_uses_cli_and_mode_c_keeps_legacy_mcp() -> None:
    report = SKILLS_ROOT / "operations/vss-generate-video-report"
    mode_b = (report / "references/report-types/incident-range.md").read_text()
    mode_c = (report / "references/report-types/sop-compliance.md").read_text()

    assert "vss analytics incidents" in mode_b
    assert "--vlm-verdict all" in mode_b
    assert "video_analytics__get_incidents" not in mode_b
    assert "video_analytics__get_sop_report" in mode_c
    assert "VA_MCP_URL" in mode_c
