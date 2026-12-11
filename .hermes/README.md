<!--
SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Hermes Harness

Image and OpenShell policy for running the Hermes agent harness against a VSS deployment. See [`../docs/openshell.mdx`](../docs/openshell.mdx) for the canonical runnable setup, build, policy verification, sandbox bring-up, and teardown commands.

| Path | Purpose |
|---|---|
| `Dockerfile` | Builds `openshell-hermes-vss` from upstream Hermes (`HERMES_REF`), `libs/vss`, `skills/`, `plugin/`, and `policy.yaml` |
| `policy.yaml`, `boundary.yaml` | Sandbox policy and ceiling verified by `openshell-prover check` |
| `plugin/` | `vss_cli` tool plugin (`plugin.yaml`, `__init__.py`), matching the OpenClaw tool contract |
| `workspace/` | `/sandbox/AGENTS.md` and `/sandbox/TOOLS.md` loaded into Hermes sessions |

## Build Args

| Build arg | Default | Purpose |
|---|---|---|
| `BASE_IMAGE` | `nvcr.io/nvidia/base/ubuntu:24.04@sha256:8b39ffabffe34dbd03644f0d92e82587681bca5ced1cf762a9c9d6523e177b17` | Digest-pinned OS base image |
| `HERMES_REPO`, `HERMES_REF` | `https://github.com/NousResearch/hermes-agent`, `v2026.9.14` | Upstream Hermes release tag |
| `UV_IMAGE` | `ghcr.io/astral-sh/uv:0.11.24@sha256:99ea34acedc870ba4ad11a1f540a1c04267c9f30aadc465a94406f52dfda2c36` | Digest-pinned build-time Python 3.13 + wheel/venv installer |
| `VSS_PACKAGE_VERSION` | `0.0.0+local` | SemVer stamped into `nvidia-vss-core` / `nvidia-vss-cli` wheels |

## Skill Sync & Sandbox Contract

- `policy.yaml` grants `host.openshell.internal:7777` to `/usr/bin/python3.13` and `/usr/bin/curl`, plus read-only `GET` access to PyPI and GitHub for `/usr/bin/python3.13`. Inference model egress is authorized separately by the provider profile (`services/openshell/providers/*.yaml`).
- Bundled operational skills live read-only under `/opt/vss-skills/skills` and are pre-activated in `/opt/hermes/skills/vss`. After pointing the CLI at a live deployment (`vss configure --base-url <url>`), run `vss-hermes-sync` inside the sandbox to filter `$HERMES_HOME/skills/vss` against `vss configure check`.
- Runs as `sandbox` (`998:999`) with `WORKDIR /sandbox` and `CMD ["sleep", "infinity"]`.
- Pre-creates writable Harbor trial directories (`/task`, `/output`, `/logs`, `/tests`, `/solution`) listed in `policy.yaml` (`LABEL harness.contract=harbor-trial-v1`).
- Declares empty `VSS_VLM_*` environment defaults (`VSS_VLM_LOCKED=false`); see [`libs/vss/cli/README.md`](../libs/vss/cli/README.md#configure-vlm-requests).
