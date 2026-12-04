# Build and Run Auto Calibration

This directory contains the source code for the Auto Calibration microservice
(MS) and web UI. Build their container images below, then run them with the
existing VSS Docker Compose deployment.

## Prerequisites

- An x86_64 Ubuntu 24.04 host with Docker and Docker Compose.
- Git, Bash, and Python 3 on the build host. The MS build script uses
  Python 3 when flattening the image.
- Internet access for container images, dependencies, and model downloads.
- Access to the DeepStream base image on NGC.
- For running the MS: an NVIDIA GPU with NVENC, NVIDIA Driver 590 or newer,
  and NVIDIA Container Toolkit. See
  [Getting Started](../../docs/autocalib-getting-started.mdx#prerequisites).

Authenticate with NGC before building:

```bash
docker login nvcr.io --username '$oauthtoken'
```

When prompted, enter your NGC API key.

## Prepare the source

From the VSS repository root:

```bash
cd tools/auto-calibration
```

Run the build commands below from `tools/auto-calibration`, not the VSS
repository root. The MS build uses this directory as its Docker build context;
the UI build uses `UI/`. Neither build requires initialized Git submodules.

### VGGT notice

> [!WARNING]
> NOTICE — VGGT is an optional third-party model governed by Meta’s VGGT License and Acceptable Use Policy, separately from this repository’s Apache-2.0 license. The VGGT-1B-Commercial checkpoint permits commercial use subject to restrictions, including a prohibition on military applications.
>
> Before downloading or using VGGT, review and accept the applicable terms and confirm that your intended use is permitted. Redistribution of VGGT code, weights or derivatives remains subject to Meta’s agreement; these materials are not relicensed under Apache-2.0.
>
> Model and license terms:
> https://huggingface.co/facebook/VGGT-1B-Commercial
>
> VGGT is not required to use the AMC calibration method.

Model weights are not included in the source checkout. See
[optional VGGT model setup](../../docs/autocalib-getting-started.mdx#5-optional-vggt-model-setup)
for the checkpoint download and mount location.

## Build the MS image

```bash
bash server/docker/build_docker_images.sh
```

The script builds the release image, flattens it to remove deleted base-layer
codec payloads from the final artifact, and creates these tags:

- `vss-auto-calibration:latest`
- `vss-auto-calibration:3.3.0`

Use the build script rather than only running `docker build`, so the flattening
step is retained. Allow enough disk space for the DeepStream base, build
layers, and image export/import.

For a development image instead:

```bash
bash server/docker/build_docker_images.sh --dev
```

This produces `vss-auto-calibration-dev:latest` and
`vss-auto-calibration-dev:3.3.0`.

## Build the UI image

```bash
docker build -t vss-auto-calibration-ui:latest -f UI/Dockerfile UI
```

Node.js and UI dependencies are installed inside the build container; no host
Node.js installation is required.

## Run the locally built images

Follow [Getting Started](../../docs/autocalib-getting-started.mdx#deployment-steps-docker-compose)
to configure the environment, model mount, and writable projects directory in
[`deploy/docker/services/auto-calibration`](../../deploy/docker/services/auto-calibration).
Add these overrides to that deployment directory's `.env` to use your local
images instead of the published NGC images:

```dotenv
VSS_AUTO_CALIBRATION_IMAGE=vss-auto-calibration
VSS_AUTO_CALIBRATION_TAG=latest
VSS_AUTO_CALIBRATION_UI_IMAGE=vss-auto-calibration-ui
VSS_AUTO_CALIBRATION_UI_TAG=latest
```

For the development MS image, set `VSS_AUTO_CALIBRATION_IMAGE` to
`vss-auto-calibration-dev` instead.

From `deploy/docker/services/auto-calibration`, start both services:

> [!IMPORTANT]
> The default MS startup attempts to fetch missing VGGT source and weights
> even if you do not mount a checkpoint. Omitting the mount does not opt out
> of these requests. Review the VGGT terms above before starting.

```bash
docker compose --profile vss-auto-calibration --profile vss-auto-calibration-ui up -d --pull never
```

The MS entrypoint runs `service_scripts/setup_in_docker.sh` before starting the
API. Allow time for it to download model resources and build the custom parser
before checking readiness.

With the default ports, access the UI at `http://<HOST_IP>:5000` and check MS
readiness at `http://<HOST_IP>:8010/v1/ready`. Set `HOST_IP` to an address reachable
from your browser in the deployment `.env`.

To stop both services:

```bash
docker compose --profile vss-auto-calibration --profile vss-auto-calibration-ui down
```

For calibration workflows, input formats, and troubleshooting, use the
[Auto Calibration documentation](../../docs/auto-calibration.mdx).
