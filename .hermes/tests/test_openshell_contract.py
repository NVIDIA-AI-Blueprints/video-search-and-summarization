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
    match = re.search(r"```bash\n(.*?)\n```", section, re.DOTALL)
    assert match, f"missing bash block under {heading} in {path}"
    return match.group(1)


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

            env_base = {"PATH": f"{local_bin}:/usr/bin:/bin", "HOME": tmp}

            # Case 1: model-only rotation from a fresh shell finds versioned openshell
            # and preserves RUNNING_PROVIDER and RUNNING_BASE_URL when harness.env omits them.
            (tmp_path / "harness.env").write_text(
                "export HARNESS_MODEL=x\n", encoding="utf-8"
            )
            preserved = subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet + '\nprintf "%s|%s" "$HARNESS_PROVIDER" "$HARNESS_BASE_URL"',
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                preserved.stdout,
                "agent-inference-build|https://integrate.api.nvidia.com/v1",
            )

            # Case 2: explicit HARNESS_PROVIDER and HARNESS_BASE_URL in harness.env override running values.
            (tmp_path / "harness.env").write_text(
                "export HARNESS_PROVIDER=agent-inference-local\n"  # pragma: allowlist secret
                "export HARNESS_BASE_URL=http://host.openshell.internal:8000/v1\n",
                encoding="utf-8",
            )
            overridden = subprocess.run(
                [
                    "bash",
                    "--noprofile",
                    "--norc",
                    "-c",
                    snippet + '\nprintf "%s|%s" "$HARNESS_PROVIDER" "$HARNESS_BASE_URL"',
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(
                overridden.stdout,
                "agent-inference-local|http://host.openshell.internal:8000/v1",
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
                "  *printenv*HARNESS_BASE_URL*) exit 1 ;;\n"
                '  "sandbox create"*) printf "%s\\n" "$@" > ' + f"'{argv_log}' ;;\n"
                '  *) echo \'{"policy":{"network_policies":{"_provider_agent_inference_build":{}}}}\' ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            fake_os.chmod(0o755)

            step4_block = _bash_block(
                ROOT / "docs/openshell.mdx",
                "### 4. Register the inference provider and create the sandbox",
            )
            create_cmd = step4_block[step4_block.index("openshell sandbox create") :]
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
                    snippet + '\nHARNESS_IMAGE=openshell-hermes-vss:test\n' + create_cmd,
                ],
                cwd=tmp_path,
                env=env_base,
                capture_output=True,
                text=True,
                check=True,
            )
            create_args = argv_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("agent-inference-build", create_args)
            self.assertIn(
                "HARNESS_BASE_URL=https://integrate.api.nvidia.com/v1", create_args
            )
            self.assertIn(
                "HARNESS_MODEL=nvidia/llama-3.3-nemotron", create_args
            )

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
                    snippet + '\nHARNESS_IMAGE=openshell-hermes-vss:test\n' + create_cmd,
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

            # Case 5: deployment URL host/port rotation documents the policy,
            # boundary, and HAProxy Host-header prerequisites before deletion and
            # gates `openshell sandbox delete` on both `openshell-prover check`
            # reporting `within_boundary` and `/api/v1/version` succeeding with
            # the exact HTTP `Host` header from `VSS_PUBLIC_URL`.
            recreate_section = rotation_section.split(
                "**Deployment URL host or port prerequisite**", 1
            )[1]
            delete_match = re.search(
                r"```bash\n(.*?openshell sandbox delete hermes.*?)\n[ \t]*```",
                recreate_section,
                re.DOTALL,
            )
            self.assertIsNotNone(
                delete_match,
                "rotation section must contain a sandbox deletion bash block after the policy prerequisite",
            )
            assert delete_match is not None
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
            delete_block = textwrap.dedent(delete_match.group(1))

            delete_marker = tmp_path / "sandbox_deleted.marker"
            fake_os.write_text(
                "#!/bin/sh\n"
                'case "$*" in\n'
                f'  "sandbox delete hermes"*) touch "{delete_marker}" ;;\n'
                "esac\n",
                encoding="utf-8",
            )
            fake_os.chmod(0o755)

            fake_docker = versioned_bin / "docker"
            fake_docker.write_text(
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  ps) echo 'img123' ;;\n"
                "  images) echo 'img123 openshell-hermes-vss:test' ;;\n"
                "  image) exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            fake_prover = versioned_bin / "openshell-prover"

            server_state: dict[str, object] = {
                "allowed_hosts": set(),
                "status": 200,
                "body": b'{"service":"vss","version":"3.3.0"}\n',
                "requests": [],
            }

            class _VersionHandler(BaseHTTPRequestHandler):
                def do_GET(self) -> None:
                    host = self.headers.get("Host")
                    requests_log = server_state["requests"]
                    assert isinstance(requests_log, list)
                    requests_log.append((self.path, host))
                    allowed_hosts = server_state["allowed_hosts"]
                    assert isinstance(allowed_hosts, set)
                    if (
                        self.path != "/api/v1/version"
                        or host is None
                        or host.lower() not in allowed_hosts
                    ):
                        self.send_response(404)
                        self.end_headers()
                        return
                    status = server_state["status"]
                    body = server_state["body"]
                    assert isinstance(status, int)
                    assert isinstance(body, bytes)
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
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
                delete_env = {
                    "PATH": f"{versioned_bin}:/usr/bin:/bin",
                    "HOME": tmp,
                    "VSS_PUBLIC_URL": f"http://{alias_host}",
                }

                # Subcase 5a: prover prints within_boundary but exits non-zero -> deletion must not run.
                # Keep /api/v1/version healthy so only the prover exit status fails.
                server_state["allowed_hosts"] = {alias_host}
                server_state["status"] = 200
                server_state["body"] = b'{"service":"vss","version":"3.3.0"}\n'
                server_state["requests"] = []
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

                # Configure passing prover for the ingress Host-header and version checks.
                fake_prover.write_text(
                    "#!/bin/sh\necho 'result: within_boundary'\nexit 0\n",
                    encoding="utf-8",
                )
                fake_prover.chmod(0o755)

                # Subcase 5c: HAProxy rejects Host: host.openshell.internal:<port> with 404
                # (for example, HAPROXY_HOST_PORT changed while HAPROXY_PORT remained 7777) -> deletion must not run.
                server_state["allowed_hosts"] = {
                    "host.openshell.internal",
                    f"host.openshell.internal:{other_port}",
                }
                server_state["status"] = 200
                server_state["body"] = b'{"service":"vss","version":"3.3.0"}\n'
                server_state["requests"] = []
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
                    server_state["requests"], [("/api/v1/version", alias_host)]
                )

                # Subcase 5d: /api/v1/version answers 200 for the Host header but without a non-empty version -> deletion must not run.
                server_state["allowed_hosts"] = {alias_host}
                server_state["status"] = 200
                server_state["body"] = b'{"service":"vss","version":""}\n'
                server_state["requests"] = []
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
                self.assertEqual(
                    server_state["requests"], [("/api/v1/version", alias_host)]
                )

                # Subcase 5e: prover passes and /api/v1/version accepts Host: host.openshell.internal:<port> -> deletion proceeds.
                server_state["allowed_hosts"] = {alias_host}
                server_state["status"] = 200
                server_state["body"] = b'{"service":"vss","version":"3.3.0"}\n'
                server_state["requests"] = []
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
                self.assertEqual(
                    server_state["requests"], [("/api/v1/version", alias_host)]
                )

                # Subcase 5f: non-alias VSS_PUBLIC_URL with trailing slash also sends its exact Host header -> deletion proceeds.
                delete_marker.unlink()
                direct_host = f"127.0.0.1:{port}"
                server_state["allowed_hosts"] = {direct_host}
                server_state["requests"] = []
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
                self.assertEqual(
                    server_state["requests"], [("/api/v1/version", direct_host)]
                )
            finally:
                server.shutdown()
                server.server_close()

        teardown_snippet = _bash_block(ROOT / "docs/openshell.mdx", "## Teardown")
        self.assertIn(
            'export PATH="$HOME/.local/share/openshell-$OPENSHELL_TAG/bin:$PATH"',
            teardown_snippet,
        )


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
