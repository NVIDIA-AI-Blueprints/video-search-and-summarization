# Video Analytics API performance benchmark

This package measures dump-backed HTTP query latency for the Video Analytics
API. It starts Elasticsearch, loads the Warehouse 2D integration-test dump,
starts the selected API image, and measures the supported OpenAPI requests.

Kafka remains disabled. Behavior Analytics Kafka playback is a separate
benchmark.

## Prerequisites

- Docker with the Compose plugin
- `uv` for the isolated host-side Python environment
- Access to the Video Analytics API and Elasticsearch images
- Git LFS content for the JSON files under
  `test/integration-test/elasticsearch_data_dump/`

Run these commands from `services/analytics/video-analytics-api`.

## Setup

Prepare the locked Python environment:

```bash
./perf/setup/setup_environment.sh
```

Set the promoted API image to benchmark:

```bash
export ARTIFACT_REF=<video-analytics-api-image>
```

## Run

Run the default dump-backed quick test:

```bash
./perf/scripts/run_benchmark.sh
```

Select the scenario, configuration, release, and output directory explicitly:

```bash
./perf/scripts/run_benchmark.sh \
  --scenario quick_test \
  --config-id warehouse-es-dump \
  --release 3.4.0 \
  --output-json /tmp/video-analytics-api-perf
```

The lifecycle performs pre-flight checks, deploys Elasticsearch and the API,
loads the Warehouse dump, measures the endpoint matrix, writes results, and
tears down resources belonging to the run.

The runner creates the output directories before starting lifecycle stages.
A directory passed to `--output-json` stores canonical reports in its
`vss-perf-results/` subdirectory; an explicit `.json` file keeps its exact path.
Internal shell stages require an existing, writable output directory and reject
symlink paths. Use `scripts/run_benchmark.sh` to run the complete lifecycle.

Measurement inputs are defined in `perf/configs/config.yaml`. The endpoint
matrix is derived from `src/app/specification/openapi.json`. KPI thresholds are
defined in `perf/configs/kpis.yaml`.
`GET /config/calibration/image` and `GET /config/calibration/image-metadata`
use `view=plan-view` and the fixture place, not Camera `sensorId`. Camera
`sensorId` on those two returns an empty body because the uploaded fixture is
place-keyed.

## KPI behavior

Every required endpoint must meet its request-count, success-ratio, p50, and p99
limits. A violation makes the command fail while preserving the measured
latencies in the report.

The original five endpoint limits are estimates from an earlier Jenkins run.
Other GETs and calibration POSTs use provisional defaults until service owners
publish approved SLOs. They are intentionally enforced as regression gates in
this implementation.

## Results

By default, results are written beneath:

```text
perf/results/video-analytics-api_<scenario>_<config-id>/
```

The native `execution_summary.json` contains the unchanged service measurement.
The canonical dashboard report is written under `vss-perf-results/` with one
test case per API endpoint and service identity `Video-Analytics-API`.

Report publication is intentionally outside this service package.

## Cleanup safety

The standard entrypoint registers disposable data below
`/tmp/benchmark/<uid>/video-analytics-api/<execution-id>/data`.
Reports, diagnostics, shared caches and provided datasets stay outside that tree.
The shared runtime helper validates ownership and active mounts before deletion;
Jenkins performs final cleanup after collecting diagnostics.

The low-level native scripts retain their existing marker checks and custom-root
interface for manual use. The standard entrypoint rejects conflicting
`VA_API_PERF_DATA_DIR`/`VA_API_PERF_ALLOWED_ROOT` overrides, leaving those
external directories untouched. Repository/workspace roots, broad paths, symlinks
and directories without matching ownership records are never adopted.

## Tests

From the repository root:

```bash
PYTHONPATH=services/analytics/video-analytics-api/perf/benchmark:libs/vss-perf-reporting/src \
  uv run --project services/analytics/video-analytics-api/perf/setup --group dev \
  pytest services/analytics/video-analytics-api/perf/tests
```

## Supporting container images

Edit `setup/configs/images.yaml` to select this benchmark's supporting images.
It contains a flat map of image variable names to complete references:

```yaml
schema_version: 1
images:
  PERF_PROMETHEUS_IMAGE: prom/prometheus:latest
```

Use the variable names already present in the service's file. The benchmark runner
loads and validates them before deployment; no separate image setup command is
needed. Explicit nonempty environment overrides take precedence. Clear an override
to use the file's value.

Compose files refer directly to these variables. Shared Dockerfiles receive base
images through build arguments and retain their existing defaults for ordinary
blueprint deployments. Image selection does not copy or rewrite those templates.
The service under test still uses the artifact selected for the run.

`support-images.json` records the effective support image variables alongside the
run output. Image values preserve existing references and do not certify OSRB
approval or record the immutable digests pulled by Docker.

## Hardware configurations

`configs/perf-configs.yaml` declares one row per hardware target. The existing
RTX PRO 6000 Blackwell SE row and its configuration ID remain enabled and
unchanged. Additional enabled rows reuse the same Compose deployment, workload and fixtures:

| Target | Image architecture | State |
|---|---|---|
| RTXPRO6000BW-SE | `amd64` | Enabled baseline |
| H100-SXM | `amd64` | Enabled; native smoke validation pending |
| RTXPRO4500BW | `amd64` | Enabled; native smoke validation pending |
| DGX-SPARK | `arm64-igpu` | Enabled; image/setup and native smoke validation pending |
| IGX-THOR | `arm64-igpu` | Enabled; worker/image and native smoke validation pending |
| GB300 | `arm64-igpu` | Enabled; image/setup and native smoke validation pending |

The additional rows have hardware-specific IDs. Select a row through the existing
`--config-id` argument; this records its identity and does not provision a host
or choose a container architecture. Run on the matching native worker with a
compatible service image. The measurement scenario and latency calculations
remain the same on every target.

Before running a target, verify the service image and all supporting images
in `setup/configs/images.yaml` for that worker architecture, build the existing
helper images natively, install `setup/uv.lock`, and complete a smoke run plus
cleanup and report verification. An ARM tag or multi-platform manifest must
actually exist; changing the architecture field does not create one. The `arm64-igpu` image variant is selected for DGX-SPARK, IGX-THOR and GB300;
validate the actual image on each native worker.

## Execution status and latency KPIs

A completed measurement with only latency-limit violations exits successfully
from `scripts/run_benchmark.sh`. The canonical report still records the failed
KPIs, original measured values and FAIL/PARTIAL result; thresholds are unchanged.
Setup/deployment failures, missing or malformed measurements, insufficient
samples, request errors, missing KPI definitions, interruption and failed
teardown remain execution failures. The native measurement scripts keep their
existing exit conventions; the canonical entrypoint separates those outcomes.
