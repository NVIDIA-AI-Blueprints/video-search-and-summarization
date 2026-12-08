<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# OpenShell Harness for VSS

Runs the Hermes agent harness inside an [NVIDIA OpenShell](https://docs.nvidia.com/openshell/latest/) (`0.1.6`) sandbox alongside a VSS deployment.

See [`../../docs/openshell.mdx`](../../docs/openshell.mdx) for the single runnable setup, verification, VSS Web UI chat integration, key/model/endpoint rotation, troubleshooting, and teardown guide.

## Layout

| Path | Purpose |
|---|---|
| `services/openshell/providers/*.yaml` | Inference provider profiles (`agent-inference`, `agent-inference-build`, `agent-inference-local`) |
| `deploy/docker/services/openshell/` | OpenShell gateway Compose service (`compose.yml`), gateway config (`gateway.toml`), and defaults (`openshell.env`) |
| `.hermes/` | Harness `Dockerfile`, `policy.yaml`, `boundary.yaml`, `vss_cli` plugin, workspace docs, and contract tests |
| [`docs/openshell.mdx`](../../docs/openshell.mdx) | Canonical runnable setup, Web UI chat, rotation, troubleshooting, and teardown documentation |
