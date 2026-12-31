# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for the OpenShell Hermes harness plugin, policy, and docs."""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import tomllib
import yaml

ROOT = Path(os.environ.get("VSS_TEST_SOURCE_ROOT", Path(__file__).resolve().parents[2]))
HERMES_IMAGE = os.environ.get("VSS_TEST_HERMES_IMAGE")


def _load_plugin():
    spec = importlib.util.spec_from_file_location(
        "vss_hermes_plugin", ROOT / ".hermes/plugin/__init__.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip()
    return values


def _bash_block(path: Path, heading: str) -> str:
    section = path.read_text(encoding="utf-8").split(heading, 1)[1]
    match = re.search(r"```bash\n(.*?)\n[ \t]*```", section, re.DOTALL)
    assert match, f"missing bash block under {heading} in {path}"
    return match.group(1)


SANDBOX_HELPER = Path("skills/vss-build-vision-ai/scripts/openshell_sandbox.sh")
CREATE_RESPONSE = """
    jq -n --arg name "$4" --arg claim "${CLAIM_OVERRIDE-${6#vss-claim=}}" '
      {name:$name, workspace:"default", id:"sb-1", labels:{"vss-claim":$claim}}'
"""


def _assert_policy_within_boundary(policy: dict, boundary: dict) -> None:
    """Per-rule boundary subset check that runs even without openshell-prover."""
    assert policy["process"] == boundary["process"], (
        f"process mismatch: {policy['process']!r} != {boundary['process']!r}"
    )
    assert set(policy["filesystem_policy"]["read_only"]) <= set(
        boundary["filesystem_policy"]["read_only"]
    ), "filesystem_policy.read_only exceeds boundary"
    assert set(policy["filesystem_policy"]["read_write"]) <= set(
        boundary["filesystem_policy"]["read_write"]
    ), "filesystem_policy.read_write exceeds boundary"

    boundary_nets = list(boundary["network_policies"].values())
    for rule_name, net in policy["network_policies"].items():
        policy_bins = {b["path"] for b in net.get("binaries", [])}
        assert policy_bins, f"policy rule {rule_name!r} must restrict binaries"
        for ep in net["endpoints"]:
            key = (ep["host"], ep["port"], ep["protocol"])
            matches = [
                b_ep
                for b_net in boundary_nets
                if policy_bins <= {b["path"] for b in b_net.get("binaries", [])}
                for b_ep in b_net["endpoints"]
                if (b_ep["host"], b_ep["port"], b_ep["protocol"]) == key
            ]
            assert matches, (
                f"policy rule {rule_name!r} endpoint {key} with binaries "
                f"{sorted(policy_bins)} exceeds boundary"
            )
            if ep["protocol"] == "rest":
                assert ep.get("enforcement") == "enforce", (
                    f"policy rule {rule_name!r} REST endpoint {key} must set "
                    "enforcement: enforce"
                )
                assert "access" not in ep, (
                    f"policy rule {rule_name!r} REST endpoint {key} uses an "
                    f"`access` preset ({ep['access']!r}); specify explicit `rules`"
                )
                policy_rules = {
                    (r["allow"]["method"], r["allow"]["path"])
                    for r in ep.get("rules", [])
                }
                assert policy_rules, (
                    f"policy rule {rule_name!r} REST endpoint {key} must "
                    "declare explicit allow rules"
                )
                covered = any(
                    policy_rules
                    <= {
                        (r["allow"]["method"], r["allow"]["path"])
                        for r in b_ep.get("rules", [])
                        if "allow" in r
                    }
                    for b_ep in matches
                )
                assert covered, (
                    f"policy rule {rule_name!r} REST endpoint {key} allow rules "
                    f"{sorted(policy_rules)} exceed boundary"
                )


class PluginContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.plugin = _load_plugin()

    def test_register_exposes_strict_vss_cli_schema(self) -> None:
        captured: dict[str, object] = {}

        class DummyCtx:
            def register_tool(self, **kwargs: object) -> None:
                captured.update(kwargs)

        self.plugin.register(DummyCtx())
        self.assertEqual(captured["name"], "vss_cli")
        self.assertEqual(captured["toolset"], "vss")
        schema = captured["schema"]
        assert isinstance(schema, dict)
        params = schema["parameters"]
        self.assertEqual(params["required"], ["args"])
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(sorted(params["properties"]), ["args", "cwd", "timeoutSec"])

    def test_vss_cli_executes_without_shell_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pwned"
            script = Path(tmp) / "fake-vss"
            script.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n", encoding="utf-8")
            script.chmod(0o755)
            payload = f"ok; touch {marker}"
            with mock.patch.dict(
                os.environ, {"VSS_BIN": str(script), "VSS_CLI_DEFAULT_TIMEOUT_SEC": ""}
            ):
                raw = self.plugin.vss_cli_tool(
                    {"args": ["configure", payload], "cwd": tmp}
                )
            res = json.loads(raw)
            self.assertEqual(res["exitCode"], 0)
            self.assertFalse(res["timedOut"])
            self.assertFalse(res["truncated"])
            self.assertEqual(res["stdout"].splitlines(), ["configure", payload])
            self.assertFalse(marker.exists())

    def test_timeout_truncation_and_oserror_envelopes(self) -> None:
        with mock.patch.dict(os.environ, {"VSS_BIN": "/nonexistent/vss-missing"}):
            missing = json.loads(self.plugin.vss_cli_tool({"args": ["--version"]}))
        self.assertIsNone(missing["exitCode"])
        self.assertIn("FileNotFoundError", missing["stderr"])

        with mock.patch.dict(os.environ, {"VSS_BIN": sys.executable}):
            timed_out = json.loads(
                self.plugin.vss_cli_tool(
                    {"args": ["-c", "import time; time.sleep(5)"], "timeoutSec": 1}
                )
            )
            oversize = json.loads(
                self.plugin.vss_cli_tool(
                    {"args": ["-c", f"print('x' * {self.plugin._MAX_CAPTURE + 64})"]}
                )
            )
        self.assertTrue(timed_out["timedOut"])
        self.assertEqual(timed_out["signal"], "SIGTERM")
        self.assertTrue(oversize["truncated"])
        self.assertTrue(oversize["stdout"].endswith("…[truncated]"))


class ConfigAndPolicyContractTests(unittest.TestCase):
    def test_gateway_toml_and_env_align_with_dockerfile_and_profiles(self) -> None:
        gw = tomllib.loads(
            (ROOT / "deploy/docker/services/openshell/gateway.toml").read_text(
                encoding="utf-8"
            )
        )
        env = _parse_env_file(ROOT / "deploy/docker/services/openshell/openshell.env")
        dockerfile = (ROOT / ".hermes/Dockerfile").read_text(encoding="utf-8")

        self.assertEqual(gw["openshell"]["version"], 2)
        self.assertEqual(
            env["OPENSHELL_GATEWAY_ENDPOINT"],
            f"http://{gw['openshell']['gateway']['bind_address']}",
        )
        self.assertIn(f"ARG HERMES_REF={env['HERMES_REF']}", dockerfile)

        profiles_dir = ROOT / "services/openshell/providers"
        default_profile = profiles_dir / f"{env['HARNESS_PROVIDER']}-profile.yaml"
        self.assertTrue(default_profile.is_file())
        for path in sorted(profiles_dir.glob("*-profile.yaml")):
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            self.assertEqual(f"{doc['id']}-profile.yaml", path.name)
            creds = doc["credentials"]
            self.assertEqual(creds[0]["env_vars"], ["HARNESS_API_KEY"])
            self.assertEqual(doc["binaries"], [{"path": "/usr/bin/python3.13"}])

    def test_policy_stays_within_boundary(self) -> None:
        policy = yaml.safe_load(
            (ROOT / ".hermes/policy.yaml").read_text(encoding="utf-8")
        )
        boundary = yaml.safe_load(
            (ROOT / ".hermes/boundary.yaml").read_text(encoding="utf-8")
        )

        self.assertEqual(
            policy["process"], {"run_as_user": "998", "run_as_group": "999"}
        )
        _assert_policy_within_boundary(policy, boundary)

        prover = shutil.which("openshell-prover")
        if prover:
            res = subprocess.run(
                [
                    prover,
                    "check",
                    str(ROOT / ".hermes/policy.yaml"),
                    "--boundary",
                    str(ROOT / ".hermes/boundary.yaml"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr or res.stdout)

    def test_boundary_checker_rejects_binary_and_method_escalation(self) -> None:
        policy = yaml.safe_load(
            (ROOT / ".hermes/policy.yaml").read_text(encoding="utf-8")
        )
        boundary = yaml.safe_load(
            (ROOT / ".hermes/boundary.yaml").read_text(encoding="utf-8")
        )

        bad_bin = copy.deepcopy(policy)
        bad_bin["network_policies"]["pypi"]["binaries"].append(
            {"path": "/usr/bin/curl"}
        )
        with self.assertRaises(AssertionError):
            _assert_policy_within_boundary(bad_bin, boundary)

        bad_method = copy.deepcopy(policy)
        bad_method["network_policies"]["github"]["endpoints"][0]["rules"].append(
            {"allow": {"method": "DELETE", "path": "/**"}}
        )
        with self.assertRaises(AssertionError):
            _assert_policy_within_boundary(bad_method, boundary)

        bad_access = copy.deepcopy(policy)
        gh_ep = bad_access["network_policies"]["github"]["endpoints"][0]
        gh_ep.pop("rules", None)
        gh_ep["access"] = "full"
        with self.assertRaises(AssertionError):
            _assert_policy_within_boundary(bad_access, boundary)

    def test_docs_use_canonical_ghcr_path_and_provider_rotation_precedence(
        self,
    ) -> None:
        docs_text = (ROOT / "docs/openshell.mdx").read_text(encoding="utf-8")
        prereq_section = docs_text.split("## Prerequisites and Configuration", 1)[
            1
        ].split("### ", 1)[0]
        self.assertIn("`curl`", prereq_section)
        self.assertIn("`jq`", prereq_section)
        self.assertIn("Python 3", prereq_section)
        self.assertIn("`python3`", prereq_section)
        self.assertIn(
            "ghcr.io/nvidia-ai-blueprints/vss/openshell-hermes-vss:${VSS_DOCS_IMAGE_TAG:-develop-latest}",
            docs_text,
        )
        self.assertNotIn(
            "ghcr.io/nvidia-ai-blueprints/video-search-and-summarization/openshell-hermes-vss",
            docs_text,
        )

        readme_text = (ROOT / "services/openshell/README.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("docs/openshell.mdx", readme_text)
        self.assertNotIn(
            "ghcr.io/nvidia-ai-blueprints/video-search-and-summarization/openshell-hermes-vss",
            readme_text,
        )

        env = _parse_env_file(ROOT / "deploy/docker/services/openshell/openshell.env")
        rotation_heading = "## Optional: Rotating Keys, Models, or Endpoints"
        snippet = _bash_block(ROOT / "docs/openshell.mdx", rotation_heading)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            (tmp_path / "deploy/docker/services/openshell").mkdir(parents=True)
            shutil.copy2(
                ROOT / "deploy/docker/services/openshell/openshell.env",
                tmp_path / "deploy/docker/services/openshell/openshell.env",
            )
            (tmp_path / SANDBOX_HELPER).parent.mkdir(parents=True)
            shutil.copy2(ROOT / SANDBOX_HELPER, tmp_path / SANDBOX_HELPER)
            # Install fake openshell ONLY in the versioned directory (fresh-shell PATH)
            # and place a decoying older stub in ~/.local/bin to verify precedence.
            versioned_bin = (
                tmp_path / ".local/share" / f"openshell-{env['OPENSHELL_TAG']}" / "bin"
            )
            versioned_bin.mkdir(parents=True)
            fake_os = versioned_bin / "openshell"
            fake_os.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                "  *printenv*HARNESS_BASE_URL*) echo 'https://integrate.api.nvidia.com/v1' ;;\n"
                "  *printenv*VSS_PUBLIC_URL*) echo 'http://host.openshell.internal:8777' ;;\n"
                '  *) echo \'{"policy":{"network_policies":{"_provider_agent_inference_build":{}}}}\' ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            fake_os.chmod(0o755)

            local_bin = tmp_path / ".local/bin"
            local_bin.mkdir(parents=True)
            old_os = local_bin / "openshell"
            old_os.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            old_os.chmod(0o755)

            env_base = {
                "PATH": f"{local_bin}:/usr/bin:/bin",
                "HOME": tmp,
                "SANDBOX_NAME": "hermes-b",
            }

            # Case 1: model-only rotation from a fresh shell finds versioned openshell
            # and preserves RUNNING_PROVIDER, RUNNING_BASE_URL, and RUNNING_VSS_PUBLIC_URL
            # when harness.env omits them.
            (tmp_path / "harness.env").write_text(
                "export HARNESS_MODEL=x\n", encoding="utf-8"
            )
            preserved = subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet
                    + '\nprintf "%s|%s|%s" "$HARNESS_PROVIDER" "$HARNESS_BASE_URL" "$VSS_PUBLIC_URL"',
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                preserved.stdout,
                "agent-inference-build|https://integrate.api.nvidia.com/v1|http://host.openshell.internal:8777",
            )

            # Case 2: explicit HARNESS_PROVIDER, HARNESS_BASE_URL, and VSS_PUBLIC_URL in
            # harness.env override running values.
            (tmp_path / "harness.env").write_text(
                "export HARNESS_PROVIDER=agent-inference-local\n"  # pragma: allowlist secret
                "export HARNESS_BASE_URL=http://host.openshell.internal:8000/v1\n"
                "export VSS_PUBLIC_URL=http://host.openshell.internal:9777\n",
                encoding="utf-8",
            )
            overridden = subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet
                    + '\nprintf "%s|%s|%s" "$HARNESS_PROVIDER" "$HARNESS_BASE_URL" "$VSS_PUBLIC_URL"',
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                overridden.stdout,
                "agent-inference-local|http://host.openshell.internal:8000/v1|http://host.openshell.internal:9777",
            )

            # Case 3: stopped sandbox where `sandbox exec ... printenv HARNESS_BASE_URL`
            # fails. Extract the specific paragraph containing "already stopped" before
            # the reload commands and verify it covers both VSS_PUBLIC_URL and the
            # required HARNESS_BASE_URL override in harness.env.
            rotation_section = docs_text.split(rotation_heading, 1)[1]
            pre_reload_text = rotation_section.split("```bash", 1)[0]
            stopped_paragraphs = [
                p.strip()
                for p in re.split(r"\n\s*\n", pre_reload_text)
                if "already stopped" in p
            ]
            self.assertEqual(
                len(stopped_paragraphs),
                1,
                "stopped-sandbox HARNESS_BASE_URL guidance paragraph must appear before the reload block",
            )
            stopped_paragraph = stopped_paragraphs[0]
            self.assertFalse(
                stopped_paragraph.startswith("|"),
                "stopped-sandbox guidance must be a prose paragraph, not a table row",
            )
            self.assertIn(
                "VSS_PUBLIC_URL",
                stopped_paragraph,
                "stopped-sandbox guidance paragraph must cover VSS_PUBLIC_URL recreation",
            )
            self.assertRegex(
                stopped_paragraph,
                r"(?i)(?:put|set)\s+`?HARNESS_BASE_URL`?\s+in(?:to)?\s+`?harness\.env`?",
                "stopped-sandbox guidance paragraph must require setting HARNESS_BASE_URL in harness.env",
            )

            argv_log = tmp_path / "sandbox_create_argv.txt"
            fake_os.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                "  *printenv*HARNESS_BASE_URL*|*printenv*VSS_PUBLIC_URL*) exit 1 ;;\n"
                '  "sandbox create"*) printf "%s\\n" "$@" > ' + f"'{argv_log}'\n"
                f"{CREATE_RESPONSE} ;;\n"
                '  *) echo \'{"policy":{"network_policies":{"_provider_agent_inference_build":{}}}}\' ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            fake_os.chmod(0o755)

            step4_block = _bash_block(
                ROOT / "docs/openshell.mdx",
                "### 4. Register the inference provider and create the sandbox",
            )
            create_cmd = step4_block[step4_block.index("create_hermes()") :]
            (tmp_path / "harness.env").write_text(
                "export HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1\n"
                "export HARNESS_MODEL=nvidia/llama-3.3-nemotron\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet
                    + "\nHARNESS_IMAGE=openshell-hermes-vss:test\n"
                    + create_cmd,
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            create_args = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(create_args[create_args.index("--name") + 1], "hermes-b")
            self.assertIn("agent-inference-build", create_args)
            self.assertIn(
                "HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1", create_args
            )
            self.assertIn("HARNESS_MODEL=nvidia/llama-3.3-nemotron", create_args)

            # Case 4: stopped sandbox recreated for a VSS_PUBLIC_URL-only change still
            # preserves the selected inference provider and HARNESS_BASE_URL while
            # passing the updated VSS_PUBLIC_URL.
            (tmp_path / "harness.env").write_text(
                "export HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1\n"
                "export VSS_PUBLIC_URL=http://host.openshell.internal:8777\n",
                encoding="utf-8",
            )
            subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet
                    + "\nHARNESS_IMAGE=openshell-hermes-vss:test\n"
                    + create_cmd,
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            vss_url_args = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("agent-inference-build", vss_url_args)
            self.assertIn(
                "HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1", vss_url_args
            )
            self.assertIn(
                "VSS_PUBLIC_URL=http://host.openshell.internal:8777", vss_url_args
            )

            # Case 5: deployment URL host/port rotation requires matching Compose
            # ports for `${HOST_INTERNAL_ALIAS}`, documents minting `CLIP_URL`
            # from a recorded `vss vios timeline` interval before changing ports,
            # documents the policy/boundary and headless ingress fallback
            # prerequisites, and gates `openshell sandbox delete` on
            # `openshell-prover check`, Host-header ingress verification
            # (`/api/v1/version` or HTTP-404 fallback `/vst/api/v1/sensor/version`),
            # and a fail-closed model-network clip download (unless
            # `REQUIRE_CLIP_CHECK=0` is set explicitly).
            recreate_section = rotation_section.split(
                "**Deployment URL host or port prerequisite**", 1
            )[1]
            bash_blocks = list(
                re.finditer(
                    r"```bash\n(.*?)\n[ \t]*```",
                    recreate_section,
                    re.DOTALL,
                )
            )
            clip_timeline_matches = [
                m
                for m in bash_blocks
                if "vss vios timeline" in m.group(1)
                and "vss vios clip" not in m.group(1)
            ]
            self.assertEqual(
                len(clip_timeline_matches),
                1,
                "rotation section must contain one interval-selection bash block using vss vios timeline",
            )
            clip_mint_matches = [
                m
                for m in bash_blocks
                if "vss vios clip" in m.group(1)
                and "vss vios timeline" not in m.group(1)
            ]
            self.assertEqual(
                len(clip_mint_matches),
                1,
                "rotation section must contain one clip-generation bash block using vss vios clip",
            )
            stopped_timeline_matches = [
                m
                for m in bash_blocks
                if "/vst/api/v1/storage/timelines" in m.group(1)
                and "/vst/api/v1/storage/file/" not in m.group(1)
            ]
            self.assertEqual(
                len(stopped_timeline_matches),
                1,
                "rotation section must contain one stopped-sandbox interval-selection bash block",
            )
            stopped_mint_matches = [
                m
                for m in bash_blocks
                if "/vst/api/v1/storage/file/" in m.group(1)
                and "/vst/api/v1/storage/timelines" not in m.group(1)
            ]
            self.assertEqual(
                len(stopped_mint_matches),
                1,
                "rotation section must contain one stopped-sandbox clip-generation bash block",
            )
            delete_matches = [
                m for m in bash_blocks if "openshell_sandbox.sh delete " in m.group(1)
            ]
            self.assertEqual(
                len(delete_matches),
                1,
                "rotation section must contain one sandbox deletion bash block after the policy prerequisite",
            )
            clip_timeline_match = clip_timeline_matches[0]
            clip_mint_match = clip_mint_matches[0]
            stopped_timeline_match = stopped_timeline_matches[0]
            stopped_mint_match = stopped_mint_matches[0]
            delete_match = delete_matches[0]
            self.assertLess(
                clip_timeline_match.end(),
                clip_mint_match.start(),
                "running-sandbox interval selection must precede clip generation",
            )
            self.assertIn(
                "END_TIME",
                recreate_section[clip_timeline_match.end() : clip_mint_match.start()],
                "running-sandbox instructions must show where to shorten END_TIME between interval selection and clip generation",
            )
            self.assertLess(
                clip_mint_match.end(),
                stopped_timeline_match.start(),
                "stopped-sandbox interval selection must appear after the running-sandbox blocks",
            )
            self.assertLess(
                stopped_timeline_match.end(),
                stopped_mint_match.start(),
                "stopped-sandbox interval selection must precede clip generation",
            )
            self.assertIn(
                "END_TIME",
                recreate_section[
                    stopped_timeline_match.end() : stopped_mint_match.start()
                ],
                "stopped-sandbox instructions must show where to shorten END_TIME between interval selection and clip generation",
            )
            self.assertLess(
                stopped_mint_match.end(),
                delete_match.start(),
                "stopped-sandbox clip-URL blocks must appear before the sandbox deletion block",
            )
            self.assertLess(
                stopped_mint_match.end(),
                recreate_section.index("**Configure HAProxy"),
                "clip-URL minting blocks must appear before changing HAProxy ports",
            )
            pre_delete_prose = recreate_section[: delete_match.start()]
            self.assertIn(".hermes/policy.yaml", pre_delete_prose)
            self.assertIn(".hermes/boundary.yaml", pre_delete_prose)
            self.assertIn("openshell-prover check", pre_delete_prose)
            self.assertIn("within_boundary", pre_delete_prose)
            self.assertIn("HAPROXY_PORT", pre_delete_prose)
            self.assertIn("HAPROXY_HOST_PORT", pre_delete_prose)
            self.assertIn("resolved.yml", pre_delete_prose)
            self.assertIn("haproxy.cfg.template", pre_delete_prose)
            self.assertIn("known_host", pre_delete_prose)
            self.assertIn("h_main", pre_delete_prose)
            self.assertIn("/api/v1/version", pre_delete_prose)
            self.assertIn("/vst/api/v1/sensor/version", pre_delete_prose)
            self.assertIn("CLIP_URL", pre_delete_prose)
            self.assertIn("REQUIRE_CLIP_CHECK", pre_delete_prose)
            self.assertIn("vss vios timeline", pre_delete_prose)
            self.assertIn("vss vios clip", pre_delete_prose)
            self.assertIn("startTime=<start>&endTime=<end>", pre_delete_prose)
            self.assertIn("vss-rtvi-vlm", pre_delete_prose)
            self.assertNotIn(
                "If `HAPROXY_PORT` and `HAPROXY_HOST_PORT` cannot match",
                pre_delete_prose,
            )
            troubleshooting_section = docs_text.split("## Troubleshooting", 1)[1]
            self.assertIn("missing route", troubleshooting_section)
            self.assertIn("rejected `Host` header", troubleshooting_section)
            self.assertIn("/vst/api/v1/sensor/version", troubleshooting_section)
            clip_timeline_block = textwrap.dedent(clip_timeline_match.group(1))
            clip_mint_block = textwrap.dedent(clip_mint_match.group(1))
            stopped_timeline_block = textwrap.dedent(stopped_timeline_match.group(1))
            stopped_mint_block = textwrap.dedent(stopped_mint_match.group(1))
            for block_name, block in (
                ("stopped-sandbox timeline", stopped_timeline_block),
                ("stopped-sandbox clip", stopped_mint_block),
            ):
                self.assertIn(
                    "--noproxy",
                    block,
                    f"{block_name} curl request must pass --noproxy",
                )
                self.assertIn(
                    "--connect-to host.openshell.internal::127.0.0.1:",
                    block,
                    f"{block_name} curl request must pass --connect-to host.openshell.internal::127.0.0.1:",
                )
            delete_block = textwrap.dedent(delete_match.group(1))

            delete_marker = tmp_path / "sandbox_deleted.marker"
            fake_os.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                f'  "sandbox delete hermes-b"*) touch "{delete_marker}" ;;\n'
                '  "sandbox list -o json") echo \'{"sandboxes":[{"name":"hermes-b","id":"sb-1","workspace":"default"}],"next_page_token":""}\' ;;\n'
                '  "forward stop 8642 hermes-b") : ;;\n'
                '  "sandbox get hermes-b -o json")\n'
                '    echo \'{"policy":{"network_policies":{"_provider_agent_inference":{}}}}\'\n'
                "    ;;\n"
                '  "sandbox exec -n hermes-b --no-tty -- printenv HARNESS_BASE_URL")\n'
                '    if [ -n "${FAKE_RUNNING_BASE_URL:-}" ]; then\n'
                '      printf "%s\\n" "$FAKE_RUNNING_BASE_URL"\n'
                "    else\n"
                "      exit 1\n"
                "    fi\n"
                "    ;;\n"
                '  "sandbox exec -n hermes-b --no-tty -- printenv VSS_PUBLIC_URL")\n'
                '    if [ -n "${FAKE_RUNNING_VSS_PUBLIC_URL:-}" ]; then\n'
                '      printf "%s\\n" "$FAKE_RUNNING_VSS_PUBLIC_URL"\n'
                "    else\n"
                "      exit 1\n"
                "    fi\n"
                "    ;;\n"
                '  "sandbox exec -n hermes-b --no-tty -- vss vios timeline --sensor dock-cam")\n'
                '    if [ -n "${FAKE_NO_RECORDINGS:-}" ]; then\n'
                '      printf \'%s\\n\' \'{"recorded":false,"type":"stream","name":"dock-cam","segments":[]}\'\n'
                "    else\n"
                '      printf \'%s\\n\' \'{"recorded":true,"type":"stream","name":"dock-cam","segments":[{"start_time":"2026-08-01T12:00:00.000Z","end_time":"2026-08-01T18:00:00.000Z"}]}\'\n'
                "    fi\n"
                "    ;;\n"
                '  "sandbox exec -n hermes-b --no-tty -- vss vios clip --sensor dock-cam --start-time 2026-08-01T12:00:00.000Z --end-time 2026-08-01T12:00:10.000Z")\n'
                '    printf \'{"media_url":"http://host.openshell.internal:%s/vst/storage/temp_files/dock-cam.mp4?token=cam123&expires=999","type":"stream","kind":"clip"}\\n\' "${FAKE_OLD_PORT:?}"\n'
                "    ;;\n"
                "  *)\n"
                '    echo "unexpected openshell args: $*" >&2\n'
                "    exit 2\n"
                "    ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_os.chmod(0o755)

            docker_exec_log = tmp_path / "docker_exec.log"
            # Mimic vss-lvs's distroless image: put a minimal curl wrapper first
            # on PATH (which ignores -o/-w and prints body) and run without relying
            # on host curl or /bin/sh.
            lvs_bin = tmp_path / "lvs_bin"
            lvs_bin.mkdir()
            lvs_curl = lvs_bin / "curl"
            lvs_curl.write_text("#!/bin/sh\necho 'not-real-curl'\n", encoding="utf-8")
            lvs_curl.chmod(0o755)
            lvs_python = lvs_bin / "python3"
            lvs_python.symlink_to(sys.executable)
            fake_docker = versioned_bin / "docker"
            fake_docker.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  ps) echo 'img123' ;;\n"
                "  images) echo 'img123 openshell-hermes-vss:test' ;;\n"
                "  image) exit 0 ;;\n"
                "  exec)\n"
                f'    printf "%s\\0" "$@" > "{docker_exec_log}"\n'
                '    if [ -n "${FAKE_DOCKER_EXEC_FAIL:-}" ]; then exit "$FAKE_DOCKER_EXEC_FAIL"; fi\n'
                "    shift 2\n"
                f'    PATH="{lvs_bin}" exec "$@"\n'
                "    ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            fake_prover = versioned_bin / "openshell-prover"

            allowed_hosts: set[str] = set()
            routes: dict[str, tuple[int, str, bytes, dict[str, str]]] = {}
            query_routes: dict[
                str,
                tuple[dict[str, list[str]], tuple[int, str, bytes, dict[str, str]]],
            ] = {}
            requests_log: list[tuple[str, str | None]] = []

            class _VersionHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    host = self.headers.get("Host")
                    requests_log.append((self.path, host))
                    parsed = urllib.parse.urlsplit(self.path)
                    route = routes.get(self.path)
                    if route is None and parsed.path in query_routes:
                        expected_qs, candidate = query_routes[parsed.path]
                        if (
                            urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                            == expected_qs
                        ):
                            route = candidate
                    if (
                        host is None
                        or host.lower() not in allowed_hosts
                        or route is None
                    ):
                        self.send_response(404)
                        self.end_headers()
                        return
                    status, content_type, body, extra_headers = route
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    for header_name, header_val in extra_headers.items():
                        self.send_header(header_name, header_val)
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, format: str, *args: object) -> None:
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), _VersionHandler)
            server_thread = threading.Thread(target=server.serve_forever, daemon=True)
            server_thread.start()
            try:
                port = server.server_address[1]
                other_port = 7777 if port != 7777 else 7778
                alias_host = f"host.openshell.internal:{port}"
                direct_host = f"127.0.0.1:{port}"
                valid_version: tuple[int, str, bytes, dict[str, str]] = (
                    200,
                    "application/json",
                    b'{"service":"vss","version":"3.3.0"}\n',
                    {},
                )
                valid_vst: tuple[int, str, bytes, dict[str, str]] = (
                    200,
                    "application/json",
                    b'{"type":"vst","version":"2.1.0"}\n',
                    {},
                )
                clip_delete_env = {
                    "PATH": f"{versioned_bin}:/usr/bin:/bin",
                    "HOME": tmp,
                    "SANDBOX_NAME": "hermes-b",
                    "SANDBOX_ID": "sb-1",
                    "VSS_PUBLIC_URL": f"http://{alias_host}",
                }
                # Isolate prover and ingress subcases (5a-5i) from the default
                # clip-check gate via the documented REQUIRE_CLIP_CHECK=0 opt-out.
                delete_env = {
                    **clip_delete_env,
                    "REQUIRE_CLIP_CHECK": "0",
                }

                # Subcase 5a: prover prints within_boundary but exits non-zero -> deletion must not run.
                # Keep /api/v1/version healthy so only the prover exit status fails.
                allowed_hosts.clear()
                allowed_hosts.add(alias_host)
                routes.clear()
                routes["/api/v1/version"] = valid_version
                requests_log.clear()
                fake_prover.write_text(
                    "#!/bin/sh\necho 'result: within_boundary'\nexit 1\n",
                    encoding="utf-8",
                )
                fake_prover.chmod(0o755)
                failed_prover = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(failed_prover.returncode, 0)
                self.assertFalse(delete_marker.exists())

                # Subcase 5b: prover exits 0 but does not report within_boundary -> deletion must not run.
                fake_prover.write_text(
                    "#!/bin/sh\necho 'result: not_within_boundary'\nexit 0\n",
                    encoding="utf-8",
                )
                fake_prover.chmod(0o755)
                bad_result = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_result.returncode, 0)
                self.assertFalse(delete_marker.exists())

                # Configure passing prover for ingress Host-header, headless, and clip checks.
                fake_prover.write_text(
                    "#!/bin/sh\necho 'result: within_boundary'\nexit 0\n",
                    encoding="utf-8",
                )
                fake_prover.chmod(0o755)

                # Subcase 5c: HAProxy rejects Host: host.openshell.internal:<port> with 404 across
                # all routes -> both probes fail and deletion must not run.
                allowed_hosts.clear()
                allowed_hosts.update(
                    {
                        "host.openshell.internal",
                        f"host.openshell.internal:{other_port}",
                    }
                )
                routes.clear()
                routes.update(
                    {
                        "/api/v1/version": valid_version,
                        "/vst/api/v1/sensor/version": valid_vst,
                    }
                )
                requests_log.clear()
                rejected_host = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(rejected_host.returncode, 0)
                self.assertFalse(delete_marker.exists())
                self.assertEqual(
                    requests_log,
                    [
                        ("/api/v1/version", alias_host),
                        ("/vst/api/v1/sensor/version", alias_host),
                    ],
                )

                # Subcase 5d: /api/v1/version answers 200 without a non-empty version -> must fail
                # without falling back to /vst/api/v1/sensor/version.
                allowed_hosts.clear()
                allowed_hosts.add(alias_host)
                routes.clear()
                routes.update(
                    {
                        "/api/v1/version": (
                            200,
                            "application/json",
                            b'{"service":"vss","version":""}\n',
                            {},
                        ),
                        "/vst/api/v1/sensor/version": valid_vst,
                    }
                )
                requests_log.clear()
                bad_version = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_version.returncode, 0)
                self.assertFalse(delete_marker.exists())
                self.assertEqual(requests_log, [("/api/v1/version", alias_host)])

                # Subcase 5e: /api/v1/version answers 503 (VSS_VERSION unset on edge) -> must fail
                # without falling back to /vst/api/v1/sensor/version.
                routes.clear()
                routes.update(
                    {
                        "/api/v1/version": (
                            503,
                            "application/json",
                            b'{"detail":"VSS_VERSION is not set"}\n',
                            {},
                        ),
                        "/vst/api/v1/sensor/version": valid_vst,
                    }
                )
                requests_log.clear()
                unset_version = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(unset_version.returncode, 0)
                self.assertFalse(delete_marker.exists())
                self.assertEqual(requests_log, [("/api/v1/version", alias_host)])

                # Subcase 5f: headless deployment omits /api/v1/version (404) but routes /vst ->
                # /vst/api/v1/sensor/version succeeds with exact Host header and deletion proceeds.
                routes.clear()
                routes["/vst/api/v1/sensor/version"] = valid_vst
                requests_log.clear()
                headless_ok = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    headless_ok.returncode, 0, headless_ok.stderr or headless_ok.stdout
                )
                self.assertTrue(delete_marker.exists())
                self.assertEqual(
                    requests_log,
                    [
                        ("/api/v1/version", alias_host),
                        ("/vst/api/v1/sensor/version", alias_host),
                    ],
                )

                # Subcase 5g: headless /vst/api/v1/sensor/version returns wrong type -> deletion must not run.
                delete_marker.unlink()
                routes.clear()
                routes["/vst/api/v1/sensor/version"] = (
                    200,
                    "application/json",
                    b'{"type":"streamer","version":"2.1.0"}\n',
                    {},
                )
                requests_log.clear()
                bad_vst = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad_vst.returncode, 0)
                self.assertFalse(delete_marker.exists())

                # Subcase 5h: standard deployment passes on /api/v1/version with Host: host.openshell.internal:<port>.
                routes.clear()
                routes["/api/v1/version"] = valid_version
                requests_log.clear()
                ok_result = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=delete_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    ok_result.returncode, 0, ok_result.stderr or ok_result.stdout
                )
                self.assertTrue(delete_marker.exists())
                self.assertEqual(requests_log, [("/api/v1/version", alias_host)])

                # Subcase 5i: non-alias VSS_PUBLIC_URL with trailing slash also sends its exact Host header.
                delete_marker.unlink()
                allowed_hosts.clear()
                allowed_hosts.add(direct_host)
                routes.clear()
                routes["/api/v1/version"] = valid_version
                requests_log.clear()
                direct_env = {
                    **delete_env,
                    "VSS_PUBLIC_URL": f"http://{direct_host}/",
                }
                direct_ok = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env=direct_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    direct_ok.returncode, 0, direct_ok.stderr or direct_ok.stdout
                )
                self.assertTrue(delete_marker.exists())
                self.assertEqual(requests_log, [("/api/v1/version", direct_host)])

                # Subcase 5j: fail-closed model-network clip gate, unchanged-URL provider/model
                # rotation without recordings, and camera-stream URL generation.
                # 5j-unchanged: changing HARNESS_PROVIDER + HARNESS_BASE_URL (or HARNESS_MODEL)
                # on a vss-lvs deployment with NO recordings succeeds automatically when the
                # running sandbox's VSS_PUBLIC_URL matches target VSS_PUBLIC_URL.
                delete_marker.unlink()
                allowed_hosts.clear()
                allowed_hosts.add(alias_host)
                routes.clear()
                routes["/api/v1/version"] = valid_version
                (tmp_path / "harness.env").write_text(
                    "export HARNESS_PROVIDER=agent-inference-build\n"  # pragma: allowlist secret
                    "export HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1\n"
                    "export HARNESS_MODEL=nvidia/llama-3.3-nemotron\n",
                    encoding="utf-8",
                )
                for target_url in (f"http://{alias_host}", f"http://{alias_host}/"):
                    if delete_marker.exists():
                        delete_marker.unlink()
                    unchanged_provider = subprocess.run(
                        [
                            "bash",
                            "--noprofile",
                            "--norc",
                            "-c",
                            snippet
                            + f'\nVSS_PUBLIC_URL="{target_url}"\n'
                            + delete_block,
                        ],
                        cwd=tmp_path,
                        env={
                            **clip_delete_env,
                            "MODEL_CONTAINER": "vss-lvs",
                            "FAKE_RUNNING_BASE_URL": "https://inference-api.nvidia.com/v1",
                            "FAKE_RUNNING_VSS_PUBLIC_URL": f"http://{alias_host}",
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertEqual(
                        unchanged_provider.returncode,
                        0,
                        unchanged_provider.stderr or unchanged_provider.stdout,
                    )
                    self.assertTrue(delete_marker.exists())
                    self.assertFalse(docker_exec_log.exists())

                # Explicit REQUIRE_CLIP_CHECK=1 still enforces CLIP_URL even when VSS_PUBLIC_URL matches.
                delete_marker.unlink()
                forced_clip_check = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env={
                        **clip_delete_env,
                        "FAKE_RUNNING_VSS_PUBLIC_URL": f"http://{alias_host}",
                        "REQUIRE_CLIP_CHECK": "1",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(forced_clip_check.returncode, 0)
                self.assertFalse(delete_marker.exists())
                self.assertFalse(docker_exec_log.exists())

                # 5j-0: when VSS_PUBLIC_URL changes (or cannot be read from a stopped sandbox),
                # the clip check stays mandatory and stops before deletion when CLIP_URL is unset or empty.
                url_changed_env = {
                    **clip_delete_env,
                    "FAKE_RUNNING_VSS_PUBLIC_URL": f"http://host.openshell.internal:{other_port}",
                }
                for missing_clip_env in (
                    url_changed_env,
                    {**url_changed_env, "CLIP_URL": ""},
                    {**url_changed_env, "MODEL_CONTAINER": "vss-lvs"},
                    clip_delete_env,  # stopped sandbox: FAKE_RUNNING_VSS_PUBLIC_URL unset
                    {**clip_delete_env, "CLIP_URL": ""},
                ):
                    missing_clip = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-c", delete_block],
                        cwd=tmp_path,
                        env=missing_clip_env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(missing_clip.returncode, 0)
                    self.assertFalse(delete_marker.exists())
                    self.assertFalse(docker_exec_log.exists())

                # Stopped sandbox with unchanged VSS_PUBLIC_URL explicitly allows REQUIRE_CLIP_CHECK=0.
                stopped_unchanged = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env={
                        **clip_delete_env,
                        "MODEL_CONTAINER": "vss-lvs",
                        "REQUIRE_CLIP_CHECK": "0",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    stopped_unchanged.returncode,
                    0,
                    stopped_unchanged.stderr or stopped_unchanged.stdout,
                )
                self.assertTrue(delete_marker.exists())
                self.assertFalse(docker_exec_log.exists())
                delete_marker.unlink()

                # 5j-1: recorded camera stream URL generation separates interval selection
                # from clip minting so an operator can shorten END_TIME on a 6-hour recording
                # before requesting the clip; unrecorded streams leave CLIP_URL empty and
                # block both clip generation and sandbox deletion.
                no_rec_result = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        clip_timeline_block
                        + '\nprintf "CLIP=%s\\n" "${CLIP_URL:-}"\n'
                        + delete_block,
                    ],
                    cwd=tmp_path,
                    env={
                        **url_changed_env,
                        "SENSOR": "dock-cam",
                        "FAKE_OLD_PORT": str(other_port),
                        "FAKE_NO_RECORDINGS": "1",
                        "CLIP_URL": f"http://{alias_host}/vst/storage/stale.mp4",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(no_rec_result.returncode, 0)
                self.assertIn("CLIP=\n", no_rec_result.stdout)
                self.assertFalse(delete_marker.exists())
                self.assertFalse(docker_exec_log.exists())

                no_rec_mint = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        clip_timeline_block + "\n" + clip_mint_block,
                    ],
                    cwd=tmp_path,
                    env={
                        **url_changed_env,
                        "SENSOR": "dock-cam",
                        "FAKE_OLD_PORT": str(other_port),
                        "FAKE_NO_RECORDINGS": "1",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(no_rec_mint.returncode, 0)

                mint_alias = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        clip_timeline_block
                        + '\nEND_TIME="2026-08-01T12:00:10.000Z"\n'
                        + clip_mint_block
                        + '\nprintf "CLIP=%s\\n" "$CLIP_URL"',
                    ],
                    cwd=tmp_path,
                    env={
                        **url_changed_env,
                        "SENSOR": "dock-cam",
                        "FAKE_OLD_PORT": str(other_port),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    mint_alias.returncode, 0, mint_alias.stderr or mint_alias.stdout
                )
                self.assertIn(
                    "START_TIME=2026-08-01T12:00:00.000Z\n", mint_alias.stdout
                )
                self.assertIn("END_TIME=2026-08-01T18:00:00.000Z\n", mint_alias.stdout)
                clip_path_and_query = (
                    "/vst/storage/temp_files/dock-cam.mp4?token=cam123&expires=999"
                )
                clip_alias_url = f"http://{alias_host}{clip_path_and_query}"
                self.assertIn(f"CLIP={clip_alias_url}\n", mint_alias.stdout)

                clip_direct_env = {
                    **url_changed_env,
                    "VSS_PUBLIC_URL": f"http://{direct_host}/",
                }
                mint_direct = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        clip_timeline_block
                        + '\nEND_TIME="2026-08-01T12:00:10.000Z"\n'
                        + clip_mint_block
                        + '\nprintf "CLIP=%s\\n" "$CLIP_URL"',
                    ],
                    cwd=tmp_path,
                    env={
                        **clip_direct_env,
                        "SENSOR": "dock-cam",
                        "FAKE_OLD_PORT": str(other_port),
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    mint_direct.returncode, 0, mint_direct.stderr or mint_direct.stdout
                )
                clip_direct_url = f"http://{direct_host}{clip_path_and_query}"
                self.assertIn(f"CLIP={clip_direct_url}\n", mint_direct.stdout)

                # 5j-2: CLIP_URL on a different origin/port -> blocked before docker exec.
                wrong_clip_origin = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env={
                        **url_changed_env,
                        "CLIP_URL": f"http://host.openshell.internal:{other_port}{clip_path_and_query}",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(wrong_clip_origin.returncode, 0)
                self.assertFalse(delete_marker.exists())
                self.assertFalse(docker_exec_log.exists())

                # 5j-3: model container cannot reach alias port (unequal HAPROXY_HOST_PORT/HAPROXY_PORT) ->
                # docker exec targets vss-rtvi-vlm without --connect-to and blocks deletion.
                refused_clip = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env={
                        **url_changed_env,
                        "CLIP_URL": clip_alias_url,
                        "FAKE_DOCKER_EXEC_FAIL": "7",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(refused_clip.returncode, 0)
                self.assertFalse(delete_marker.exists())
                exec_argv = [
                    arg
                    for arg in docker_exec_log.read_text(encoding="utf-8").split("\0")
                    if arg
                ]
                self.assertEqual(exec_argv[:3], ["exec", "vss-rtvi-vlm", "python3"])
                self.assertEqual(exec_argv[-1], clip_alias_url)
                self.assertNotIn("--connect-to", " ".join(exec_argv))

                # 5j-4: inner python3 receives 0-byte 200 or 302 redirect on generated CLIP_URL -> blocks deletion.
                allowed_hosts.clear()
                allowed_hosts.add(direct_host)
                bad_clip_routes: tuple[tuple[int, str, bytes, dict[str, str]], ...] = (
                    (200, "video/mp4", b"", {}),
                    (302, "text/plain", b"redirect", {"Location": "/kibana/"}),
                )
                for bad_clip_route in bad_clip_routes:
                    routes.clear()
                    routes.update(
                        {
                            "/api/v1/version": valid_version,
                            clip_path_and_query: bad_clip_route,
                        }
                    )
                    bad_clip = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-c", delete_block],
                        cwd=tmp_path,
                        env={
                            **clip_direct_env,
                            "CLIP_URL": clip_direct_url,
                        },
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    self.assertNotEqual(bad_clip.returncode, 0)
                    self.assertFalse(delete_marker.exists())

                # 5j-5: inner python3 downloads non-empty clip bytes for generated stream CLIP_URL
                # (preserving path and query) from custom MODEL_CONTAINER -> deletion proceeds.
                docker_exec_log.write_text("", encoding="utf-8")
                routes.clear()
                routes.update(
                    {
                        "/api/v1/version": valid_version,
                        clip_path_and_query: (
                            200,
                            "video/mp4",
                            b"\x00\x00\x00\x18ftypmp42",
                            {},
                        ),
                    }
                )
                requests_log.clear()
                good_clip = subprocess.run(
                    ["bash", "--noprofile", "--norc", "-c", delete_block],
                    cwd=tmp_path,
                    env={
                        **clip_direct_env,
                        "MODEL_CONTAINER": "vss-lvs",
                        "CLIP_URL": clip_direct_url,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    good_clip.returncode, 0, good_clip.stderr or good_clip.stdout
                )
                self.assertTrue(delete_marker.exists())
                self.assertIn((clip_path_and_query, direct_host), requests_log)
                lvs_argv = [
                    arg
                    for arg in docker_exec_log.read_text(encoding="utf-8").split("\0")
                    if arg
                ]
                self.assertEqual(lvs_argv[:3], ["exec", "vss-lvs", "python3"])
                self.assertEqual(lvs_argv[-1], clip_direct_url)

                # Subcase 5k: stopped-sandbox host curl clip-URL minting separates interval
                # selection from clip generation so an operator can shorten END_TIME on a
                # 6-hour recording (12:00 to 18:00 -> 12:00:10) before calling curl, and works
                # without a host DNS / /etc/hosts entry for host.openshell.internal by passing
                # --noproxy and --connect-to host.openshell.internal::127.0.0.1: on both
                # requests while preserving Host: host.openshell.internal:<port>.
                delete_marker.unlink()
                docker_exec_log.unlink()
                allowed_hosts.clear()
                allowed_hosts.add(alias_host)
                routes.clear()
                query_routes.clear()
                routes["/vst/api/v1/storage/timelines"] = (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "empty-cam": [],
                            "cam-02": [
                                {
                                    "startTime": "2026-08-01T12:00:00.000Z",
                                    "endTime": "2026-08-01T18:00:00.000Z",
                                }
                            ],
                        }
                    ).encode("utf-8"),
                    {},
                )
                expected_clip_qs = {
                    "startTime": ["2026-08-01T12:00:00.000Z"],
                    "endTime": ["2026-08-01T12:00:10.000Z"],
                    "blocking": ["true"],
                }
                query_routes["/vst/api/v1/storage/file/cam-02/url"] = (
                    expected_clip_qs,
                    (
                        200,
                        "application/json",
                        b'{"videoUrl":"http://vst-ingress:30888/vst/storage/temp_files/cam-02.mp4?token=stop123&expires=999"}\n',
                        {},
                    ),
                )
                requests_log.clear()
                stopped_mint_env = {
                    **clip_delete_env,
                    "http_proxy": "http://127.0.0.1:1",
                    "HTTP_PROXY": "http://127.0.0.1:1",
                }
                stopped_mint = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        stopped_timeline_block
                        + '\nEND_TIME="2026-08-01T12:00:10.000Z"\n'
                        + stopped_mint_block
                        + '\nprintf "CLIP=%s\\n" "$CLIP_URL"',
                    ],
                    cwd=tmp_path,
                    env=stopped_mint_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    stopped_mint.returncode,
                    0,
                    stopped_mint.stderr or stopped_mint.stdout,
                )
                self.assertIn("RESOLVED_STREAM_ID=cam-02\n", stopped_mint.stdout)
                self.assertIn(
                    "START_TIME=2026-08-01T12:00:00.000Z\n", stopped_mint.stdout
                )
                self.assertIn(
                    "END_TIME=2026-08-01T18:00:00.000Z\n", stopped_mint.stdout
                )
                self.assertIn(
                    f"CLIP=http://{alias_host}/vst/storage/temp_files/cam-02.mp4?token=stop123&expires=999\n",
                    stopped_mint.stdout,
                )
                self.assertEqual(len(requests_log), 2)
                self.assertEqual(
                    requests_log[0], ("/vst/api/v1/storage/timelines", alias_host)
                )
                self.assertEqual(requests_log[1][1], alias_host)
                clip_req = urllib.parse.urlsplit(requests_log[1][0])
                self.assertEqual(clip_req.path, "/vst/api/v1/storage/file/cam-02/url")
                self.assertEqual(
                    urllib.parse.parse_qs(clip_req.query, keep_blank_values=True),
                    expected_clip_qs,
                )

                # Relative /storage/... videoUrl from VST is re-anchored under /vst/ on VSS_PUBLIC_URL.
                query_routes["/vst/api/v1/storage/file/cam-02/url"] = (
                    expected_clip_qs,
                    (
                        200,
                        "application/json",
                        b'{"videoUrl":"/storage/temp_files/cam-02.mp4?token=rel123"}\n',
                        {},
                    ),
                )
                stopped_mint_rel = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        stopped_timeline_block
                        + '\nEND_TIME="2026-08-01T12:00:10.000Z"\n'
                        + stopped_mint_block
                        + '\nprintf "CLIP=%s\\n" "$CLIP_URL"',
                    ],
                    cwd=tmp_path,
                    env=stopped_mint_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    stopped_mint_rel.returncode,
                    0,
                    stopped_mint_rel.stderr or stopped_mint_rel.stdout,
                )
                self.assertIn(
                    f"CLIP=http://{alias_host}/vst/storage/temp_files/cam-02.mp4?token=rel123\n",
                    stopped_mint_rel.stdout,
                )

                # Short recording works directly across both blocks without overriding END_TIME.
                routes["/vst/api/v1/storage/timelines"] = (
                    200,
                    "application/json",
                    json.dumps(
                        {
                            "cam-02": [
                                {
                                    "startTime": "2026-08-01T12:00:00.000Z",
                                    "endTime": "2026-08-01T12:00:10.000Z",
                                }
                            ],
                        }
                    ).encode("utf-8"),
                    {},
                )
                stopped_mint_default = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        stopped_timeline_block
                        + "\n"
                        + stopped_mint_block
                        + '\nprintf "CLIP=%s\\n" "$CLIP_URL"',
                    ],
                    cwd=tmp_path,
                    env=stopped_mint_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    stopped_mint_default.returncode,
                    0,
                    stopped_mint_default.stderr or stopped_mint_default.stdout,
                )
                self.assertIn(
                    f"CLIP=http://{alias_host}/vst/storage/temp_files/cam-02.mp4?token=rel123\n",
                    stopped_mint_default.stdout,
                )

                # Empty timelines from VST leave CLIP_URL empty and fail closed before
                # both clip generation and sandbox deletion.
                routes["/api/v1/version"] = valid_version
                routes["/vst/api/v1/storage/timelines"] = (
                    200,
                    "application/json",
                    b"{}\n",
                    {},
                )
                requests_log.clear()
                stopped_empty_mint = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        stopped_timeline_block + "\n" + stopped_mint_block,
                    ],
                    cwd=tmp_path,
                    env=stopped_mint_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(stopped_empty_mint.returncode, 0)
                self.assertEqual(
                    requests_log, [("/vst/api/v1/storage/timelines", alias_host)]
                )

                stopped_empty = subprocess.run(
                    [
                        "bash",
                        "--noprofile",
                        "--norc",
                        "-c",
                        stopped_timeline_block
                        + '\nprintf "CLIP=%s\\n" "${CLIP_URL:-}"\n'
                        + delete_block,
                    ],
                    cwd=tmp_path,
                    env={
                        **stopped_mint_env,
                        "CLIP_URL": f"http://{alias_host}/vst/storage/stale.mp4",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(stopped_empty.returncode, 0)
                self.assertIn("CLIP=\n", stopped_empty.stdout)
                self.assertFalse(delete_marker.exists())
                self.assertFalse(docker_exec_log.exists())
            finally:
                server.shutdown()
                server.server_close()

        teardown_snippet = _bash_block(
            ROOT / "docs/openshell.mdx", "**Optional gateway removal:**"
        )
        self.assertIn(
            'export PATH="$HOME/.local/share/openshell-$OPENSHELL_TAG/bin:$PATH"',
            teardown_snippet,
        )


class SandboxLifecycleTests(unittest.TestCase):
    """Run the guide and BVAI snippets against a disposable checkout and fake CLIs."""

    guide = ROOT / "docs/openshell.mdx"
    skill = Path("skills/vss-build-vision-ai")
    harness = ROOT / skill / "references/agent-harness.md"
    teardown = ROOT / skill / "references/teardown.md"
    empty = '{"sandboxes":[],"next_page_token":""}'
    occupied = '{"sandboxes":[{"workspace":"default","name":"hermes","id":"sb-2"}],"next_page_token":""}'
    owned = occupied.replace("hermes", "hermes-b").replace("sb-2", "sb-1")

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.record = self.root / "_builds/demo/sandbox"
        self.identity = self.record.with_suffix(".id")
        self.record.parent.mkdir(parents=True)
        for path in (
            Path("deploy/docker/services/openshell/openshell.env"),
            self.skill / "scripts/check_openshell_gateway.sh",
            SANDBOX_HELPER,
        ):
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, self.root / path)
        for name, body in {
            "git": 'echo "$PWD"',
            "pgrep": "exit 1",
            "sleep": ":",
            "curl": 'exit "${CURL_RC:-0}"',
            "docker": """
                case "$1" in
                  compose) exit 0 ;;
                  network) echo "${BRIDGE-172.17.0.1}"; exit "${INSPECT_RC:-0}" ;;
                  ps) echo "${STATE-running}"; exit "${PS_RC:-0}" ;;
                  volume) echo "${VOLUME:-}"; exit "${VOLUME_RC:-0}" ;;
                  *) exit 99 ;;
                esac""",
            "openshell": """
                case "$*" in
                  "gateway list -o json") echo "$GATEWAYS" ;;
                  "sandbox create "*)
                    """
            + CREATE_RESPONSE
            + """
                    exit "${CREATE_RC:-0}" ;;
                  "sandbox list -o json"|"sandbox list --all-workspaces -o json")
                    if grep -q '^openshell sandbox delete ' "$HOME/log"; then
                      echo "$AFTER"; exit "${AFTER_RC:-0}"
                    fi
                    if grep -q '^openshell forward stop ' "$HOME/log"; then
                      echo "${BEFORE_DELETE-$PAGE}"; exit 0
                    fi
                    echo "$PAGE"; exit "${LIST_RC:-0}" ;;
                  "sandbox delete "*)
                    echo "$DELETE_MESSAGE"; exit "${DELETE_RC:-0}" ;;
                esac""",
        }.items():
            stub = self.root / name
            stub.write_text('#!/bin/sh\necho "${0##*/} $*" >> "$HOME/log"\n' + body)
            stub.chmod(0o755)

    def execute(
        self, code: str, *, interactive: bool = False, **env: str
    ) -> subprocess.CompletedProcess:
        (self.root / "log").write_text("")
        return subprocess.run(
            [
                "bash",
                "--noprofile",
                "--norc",
                "-ic" if interactive else "-c",
                code.replace("<name>", "demo"),
            ],
            cwd=self.root,
            env={
                "HOME": str(self.root),
                "PATH": f"{self.root}:/usr/bin:/bin",
                "PAGE": self.empty,
                "AFTER": self.empty,
                "GATEWAYS": '[{"endpoint":"http://127.0.0.1:8080","name":"local"}]',
                **env,
            },
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )

    def test_unexpected_sandbox_action_fails_closed(self) -> None:
        # Exercise dispatch even if sourced settings change the validated action.
        settings = self.root / "deploy/docker/services/openshell/openshell.env"
        with settings.open("a") as stream:
            stream.write("\naction=unexpected\n")
        result = self.execute(
            f"bash {SANDBOX_HELPER} delete hermes-b sb-1", PAGE=self.owned
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(
            (self.root / "log").read_text(), "openshell sandbox list -o json\n"
        )

    def test_selected_name_reaches_setup_api_and_forward(self) -> None:
        # Skip the installer; run the real selection, registration and create commands.
        setup = _bash_block(self.guide, "### 1. Install")
        selection = (
            setup[setup.index("setup_openshell()") : setup.index("case ")]
            + "}\nsetup_openshell\n"
        )
        record = _bash_block(self.harness, "## Bring-up")
        restore = _bash_block(self.harness, "In each new shell")
        for name in ("hermes", "hermes-b"):
            with self.subTest(name=name):
                env = (
                    {}
                    if name == "hermes"
                    else {"SANDBOX_NAME": name, "PAGE": self.occupied}
                )
                (self.root / "harness.env").write_text("SANDBOX_NAME=hermes\n")
                code = "\n".join(
                    [
                        selection,
                        _bash_block(self.guide, "### 2. Start"),
                        record,
                        _bash_block(self.guide, "### 4. Register"),
                        "unset SANDBOX_NAME SANDBOX_ID",
                        f"export PAGE='{self.owned.replace('hermes-b', name)}'",
                        restore,
                        _bash_block(self.guide, "### 5. Verify"),
                        _bash_block(self.guide, "## Optional: Rotating"),
                        _bash_block(self.guide, "**Rotate `HARNESS_API_KEY` only**"),
                        _bash_block(self.guide, "## Optional: Connect"),
                    ]
                )
                result = self.execute("set -e\n" + code, **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.record.read_text(), name + "\n")
                self.assertEqual(self.identity.read_text(), "sb-1\n")
                calls = (self.root / "log").read_text()
                self.assertIn(f"sandbox create --name {name} ", calls)
                self.assertIn(f"sandbox exec -n {name} -- vss configure check", calls)
                self.assertIn(f"sandbox stop {name}\n", calls)
                self.assertIn(f"sandbox start {name}\n", calls)
                self.assertIn(f"forward start -d 172.17.0.1:8642 {name}\n", calls)
                for path in ("health", "v1/chat/completions"):
                    self.assertIn(
                        f"http://default--{name}.openshell.localhost:8080/{path}", calls
                    )
                self.record.unlink()
                self.identity.unlink()
        self.assertNotEqual(
            self.execute(selection + record, PAGE=self.occupied).returncode, 0
        )
        self.assertFalse(self.record.exists())
        self.assertNotEqual(self.execute(restore).returncode, 0)
        self.record.write_text("hermes-b\n")
        self.assertNotEqual(self.execute(selection + record).returncode, 0)
        self.assertEqual(self.record.read_text(), "hermes-b\n")
        step2 = _bash_block(self.guide, "### 2. Start")
        gateway = '{"endpoint":"http://127.0.0.1:8080","name":"local"}'
        for output in ("", "[{}]", f"[{gateway},{gateway}]"):
            self.assertNotEqual(
                self.execute(selection + step2, GATEWAYS=output).returncode, 0
            )

    def test_bridge_readiness_resolves_gateway_in_a_fresh_shell(self) -> None:
        start = _bash_block(self.guide, "## Optional: Connect")
        probe = _bash_block(self.guide, "**Verify the bridge forward**")
        for env in ({}, {"HG": "192.0.2.1"}):
            result = self.execute(
                start + "\n" + probe,
                SANDBOX_NAME="hermes-b",
                BRIDGE="172.30.0.1",
                **env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = (self.root / "log").read_text()
            self.assertIn("forward start -d 172.30.0.1:8642 hermes-b\n", calls)
            self.assertIn("openshell forward list\n", calls)
            self.assertIn("http://172.30.0.1:8642/health\n", calls)

        for env in ({"INSPECT_RC": "1"}, {"BRIDGE": ""}):
            self.assertNotEqual(
                self.execute(probe, HG="192.0.2.1", **env).returncode, 0
            )
            self.assertNotIn("curl", (self.root / "log").read_text())
            self.assertNotEqual(
                self.execute(start, SANDBOX_NAME="hermes", **env).returncode, 0
            )
            self.assertNotIn("forward start", (self.root / "log").read_text())
        self.assertEqual(self.execute(probe, CURL_RC="22").returncode, 22)

    def test_failed_create_cannot_claim_another_build(self) -> None:
        record = _bash_block(self.harness, "## Bring-up")
        create = _bash_block(self.guide, "### 4. Register")
        teardown = _bash_block(self.teardown, "## Harness sandbox")
        for env in ({"CREATE_RC": "1"}, {"CLAIM_OVERRIDE": "other-build"}):
            with self.subTest(env=env):
                result = self.execute(
                    record + "\n" + create, SANDBOX_NAME="hermes", **env
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.record.read_text(), "hermes\n")
                self.assertFalse(self.identity.exists())
                self.assertNotEqual(
                    self.execute(teardown, PAGE=self.occupied).returncode, 0
                )
                self.assertNotIn("sandbox delete", (self.root / "log").read_text())
                self.assertNotIn("forward stop", (self.root / "log").read_text())
                self.record.unlink()

    def test_delete_propagates_errors_and_confirms_absence(self) -> None:
        self.record.write_text("hermes-b\n")
        self.identity.write_text("sb-1\n")
        code = _bash_block(self.teardown, "## Harness sandbox")
        failed = self.execute(
            code, PAGE=self.owned, DELETE_RC="7", DELETE_MESSAGE="gateway not found"
        )
        self.assertEqual(failed.returncode, 7)
        self.assertTrue(self.identity.exists())
        self.assertNotIn(
            "sandbox list", (self.root / "log").read_text().split("sandbox delete")[-1]
        )
        for page in (
            self.owned.replace("sb-1", "sb-2"),
            self.owned.replace('""', '"more"'),
            self.owned.replace("default", "other"),
            self.owned.replace("sb-1", ""),
            self.owned + "\n" + self.empty,
            "",
        ):
            self.assertNotEqual(self.execute(code, PAGE=page).returncode, 0)
            self.assertNotIn("sandbox delete", (self.root / "log").read_text())
            self.assertNotIn("forward stop", (self.root / "log").read_text())
        swapped = self.execute(
            code, PAGE=self.owned, BEFORE_DELETE=self.owned.replace("sb-1", "sb-3")
        )
        self.assertNotEqual(swapped.returncode, 0)
        self.assertNotIn("sandbox delete", (self.root / "log").read_text())
        self.assertEqual(self.execute(code, PAGE=self.empty).returncode, 0)
        self.assertNotIn("sandbox delete", (self.root / "log").read_text())
        self.assertNotIn("forward stop", (self.root / "log").read_text())
        for message in ("Deleted sandbox hermes-b", "Sandbox hermes-b already deleted"):
            self.identity.write_text("sb-1\n")
            result = self.execute(
                code, DELETE_MESSAGE=message, PAGE=self.owned, AFTER=self.occupied
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = (self.root / "log").read_text()
            self.assertIn("forward stop 8642 hermes-b\n", calls)
            self.assertIn("sandbox delete hermes-b\n", calls)
        for env in ({"AFTER_RC": "1"}, {"AFTER": self.owned}):
            self.identity.write_text("sb-1\n")
            self.assertNotEqual(
                self.execute(code, PAGE=self.owned, **env).returncode, 0
            )
            self.assertFalse(self.identity.exists())
            self.assertEqual((self.root / "log").read_text().count("sandbox delete"), 1)
            retry = _bash_block(self.teardown, "repeat only this read-only check")
            for block in (retry, code):
                replacement = self.owned.replace("sb-1", "sb-3")
                self.assertEqual(self.execute(block, PAGE=replacement).returncode, 0)
                self.assertNotIn("sandbox delete", (self.root / "log").read_text())
                self.assertNotIn("forward stop", (self.root / "log").read_text())

    def test_standalone_delete_and_gateway_removal_are_independent(self) -> None:
        guide = _bash_block(self.guide, "## Teardown")
        self.assertNotEqual(self.execute(guide).returncode, 0)
        env = {"SANDBOX_NAME": "hermes-b", "SANDBOX_ID": "sb-1"}
        self.assertEqual(self.execute(guide, PAGE=self.owned, **env).returncode, 0)
        self.assertIn("sandbox delete hermes-b\n", (self.root / "log").read_text())
        wait = _bash_block(self.guide, "After the gateway accepts deletion")
        self.assertNotEqual(self.execute(wait, PAGE=self.owned, **env).returncode, 0)
        self.assertEqual(self.execute(wait, PAGE=self.occupied, **env).returncode, 0)
        self.assertNotIn("sandbox delete", (self.root / "log").read_text())
        gate = _bash_block(self.guide, "**Optional gateway removal:**")
        self.assertNotEqual(self.execute(gate, PAGE=self.occupied).returncode, 0)
        self.assertEqual(self.execute(gate).returncode, 0)

    def test_validation_does_not_exit_the_calling_shell(self) -> None:
        for heading in (
            "### 1. Install",
            "## Teardown",
            "**Optional gateway removal:**",
            "## Optional: Rotating",
        ):
            code = _bash_block(self.guide, heading)
            if heading == "### 1. Install":
                code = code[code.index("setup_openshell()") :]
            result = self.execute(
                code + '\nprintf "alive:%s" "$?"',
                interactive=True,
                SANDBOX_NAME="bad_name",
                PAGE=self.occupied,
            )
            self.assertEqual(result.stdout, "alive:1", heading)
            self.assertNotIn("sandbox delete", (self.root / "log").read_text())

    def test_gateway_requires_one_complete_empty_page(self) -> None:
        self.record.write_text("hermes\n")
        gate = _bash_block(self.teardown, "## Shared gateway")
        for env in (
            {"PAGE": self.occupied},
            {"PAGE": self.occupied.replace("default", "other")},
            {"PAGE": self.empty.replace('""', '"more"')},
            {"PAGE": self.occupied + "\n" + self.empty},
            {"PAGE": ""},
            {"PAGE": "not json"},
            {"PAGE": "{}"},
            {"LIST_RC": "1"},
            {"PS_RC": "1"},
            {"STATE": "running\nrunning"},
            {"STATE": "exited"},
            {"STATE": "", "VOLUME": "vss_openshell-data"},
            {"STATE": "", "VOLUME_RC": "1"},
        ):
            with self.subTest(env=env):
                self.assertNotEqual(self.execute(gate, **env).returncode, 0)
        self.assertEqual(self.execute(gate, STATE="").returncode, 0)
        self.assertEqual(self.execute(gate).returncode, 0)
        self.assertIn(
            "sandbox list --all-workspaces -o json", (self.root / "log").read_text()
        )
        for heading in ("## Default teardown", "### Tear down while preserving"):
            code = _bash_block(self.teardown, heading)
            self.assertNotEqual(self.execute(code, PAGE=self.occupied).returncode, 0)
            self.assertNotIn("docker compose", (self.root / "log").read_text())


@unittest.skipUnless(
    HERMES_IMAGE, "Set VSS_TEST_HERMES_IMAGE to run container smoke checks"
)
class BuiltImageContractTests(unittest.TestCase):
    def test_bundled_manifest_prevents_skill_resurrection_on_first_boot(self) -> None:
        script = (
            "set -eu\n"
            "test -f /sandbox/.hermes/skills/.bundled_manifest\n"
            "test -f /etc/openshell/policy.yaml\n"
            'test "$(command -v vss)" = /usr/local/vss/bin/vss\n'
            "mkdir -p /tmp/mockbin\n"
            "printf '#!/bin/sh\\nprintf \"commands:\\\\n  vlm        available\\\\n  alerts     unavailable\\\\n\"\\n'"
            " > /tmp/mockbin/vss\n"
            "chmod 755 /tmp/mockbin/vss\n"
            "vss-hermes-sync --vss /tmp/mockbin/vss\n"
            "before=$(find /sandbox/.hermes/skills/vss -name SKILL.md | wc -l)\n"
            "HERMES_HOME=/sandbox/.hermes PYTHONPATH=/opt/hermes /opt/hermes/.venv/bin/python -I -c "
            "'from tools.skills_sync import sync_skills; sync_skills(quiet=True)'\n"
            "after=$(find /sandbox/.hermes/skills/vss -name SKILL.md | wc -l)\n"
            'test "$before" -lt 7 && test "$after" -eq "$before"\n'
        )
        res = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "-i",
                HERMES_IMAGE,
                "sh",
                "-s",
            ],
            input=script,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)


if __name__ == "__main__":
    unittest.main()
