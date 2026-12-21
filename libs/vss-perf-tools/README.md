# Performance setup tools

`support_images.py` loads a service-owned `perf/setup/configs/images.yaml`.
It validates and exports image variables; it does not copy or rewrite Compose
files or Dockerfiles. This source-only helper uses PyYAML from the existing
isolated perf environment and adds no application dependency.

```yaml
schema_version: 1
images:
  PERF_KAFKA_IMAGE: confluentinc/cp-kafka:8.3.0
  PERF_ELASTICSEARCH_BASE_IMAGE: docker.elastic.co/elasticsearch/elasticsearch:9.4.4
```

Perf-owned Compose files refer directly to required image variables:

```yaml
services:
  kafka:
    image: ${PERF_KAFKA_IMAGE:?Load the performance image configuration}
```

Shared blueprint Compose files retain their existing deployment default:

```yaml
image: ${PERF_KAFKA_IMAGE:-confluentinc/cp-kafka:8.3.0}
```

For locally built services, Compose forwards named base-image build arguments.
Shared Dockerfiles retain their original base as the ARG default, so a deployment
without perf variables uses the same base image as before:

```dockerfile
ARG PERF_ELASTICSEARCH_BASE_IMAGE=docker.elastic.co/elasticsearch/elasticsearch:9.4.4
FROM ${PERF_ELASTICSEARCH_BASE_IMAGE}
```

The normal service benchmark entrypoint loads its file automatically. For manual
Compose use, load it from the repository root using that service's perf Python:

```bash
image_environment="$(services/analytics/video-analytics-api/perf/setup/.venv/bin/python \
  libs/vss-perf-tools/support_images.py \
  --config services/analytics/video-analytics-api/perf/setup/configs/images.yaml \
  --shell)" && eval "$image_environment"
```

Explicit nonempty environment overrides win and are validated. The optional
`--snapshot <path>` writes the effective image variables to JSON. Neither config
nor snapshot contains credentials. The target artifact is deliberately excluded
from the supporting image file and stays controlled by the benchmark runner.

Image approval, registry migration, and tag upgrades are separate work. Existing
mutable tags remain unchanged. Snapshots record references, not Docker's resolved
image digests. RTVI Embed's downloaded VST package remains a separate unverified
inventory; its four explicit image overrides are configured in the same flat map.

Run `pytest libs/vss-perf-tools/tests` in a perf test environment to validate the
loader, deployment defaults, build-argument forwarding, and Compose interpolation.
Compose tests need the Docker Compose CLI but do not start containers or pull images.

## Disposable runtime directories

The six service `scripts/run_benchmark.sh` entrypoints use the stdlib-only
`runtime_session.py` bridge. It creates and registers a private execution tree:

```text
/tmp/benchmark/<uid>/<service>/<execution-id>/
```

The bridge changes storage locations, not workloads, measurements, KPI decisions,
images or shared cache configuration. BA and Video Analytics API receive a `data/`
child. RTVI VLM/Embed stage VST, generated environment files and their cache-cleaner
PID file here. LVS uses a private copy of Compose assets and relative configmaps.
Alerts stages its deployment here using the same registration.

`PERF_OUTPUT_DIR`/`--output-json`, native reports, diagnostics, datasets, model
caches, virtual environments and shared Docker volumes remain external. Explicit
BA/VAA data-root or RTVI VST overrides conflicting with this disposable layout
are rejected without adopting or deleting the external data. Persistent directory
overrides overlapping the runtime are rejected too. Do not place reports or
shared inputs inside `/tmp/benchmark`.

Under Jenkins, registration and a hash-pinned cleanup helper live in the private
lifecycle session. The parent guard collects evidence, removes owned resources,
then calls the helper. Local entrypoints clean after service teardown and save a
receipt under the report directory's `diagnostics/`. If a service already wrote
`runtime-cleanup-status.json`, the outer bridge writes
`runtime-session-cleanup-status.json` instead, preserving the original evidence. Native LVS short-option runs
without `-d` retain their stack and registered runtime, preserving their existing
behavior; use the standard common interface for automatic teardown. Local private
registrations remain in `.runtime-registration/` under the report root; do not
publish these ownership records as report evidence.

`runtime_cleanup.py` verifies the private registration, service/execution path,
parent ownership, directory inode/device and ownership marker. Container bind
references and host mounts are checked before removal. A bounded `sudo -n` retry
handles container-created files only when ordinary removal is denied. A read-only
host-root monitoring bind is tolerated; unowned runtime binds still block cleanup.
No global prune, recursive discovery/adoption, shared-data deletion or symlink
following is allowed. A missing registration never authorizes cleanup.

The root is created as user-private `0700` if missing. For multiple benchmark
users an administrator can provision a root-owned sticky `1777` directory instead;
existing permissions are verified, never silently changed. UID and service parents
must be private `0700` directories owned by the benchmark user.

Previously registered flat `/tmp/benchmark/alerts-perf-*` trees remain supported.
Registered legacy `/tmp/alerts-perf-*` trees are skipped with a warning and a
`skipped` receipt (`reason: legacy_runtime_path`); maintain them separately.
Jenkins checks this policy before invoking old pinned helpers. Owned resource
cleanup and normal GPU/port readiness checks still apply after a directory skip.
A skipped directory is not proof that a node is ready. Retain private registrations
and pinned helper metadata for recovery; keep report/diagnostic archives unchanged.

## Benchmark result versus execution outcome

A completed evaluation may retain FAIL/PARTIAL test cases while its service
entrypoint returns zero. Jenkins reads the unchanged canonical statuses to mark
failed evaluations; `metadata.execution_outcome=completed` keeps a KPI-only
failure from failing the overall job. Another hardware/scenario's operational
failure still fails the job.

BA and Video Analytics API use `evaluation_outcome.py` to recognize measured
latency-limit violations. BA sample counts come from `topics.<name>.total`,
while corrected latency stays under `corrected`; API counts live beside endpoint
latency. Missing/invalid samples, missing KPI configuration, stage errors and
teardown/interrupt exit codes must not be treated as completed evaluations.

RTVI VLM/Embed preserve the dedicated completed-test-failure code internally;
their standard wrappers normalize it only after report finalization. Explicit
execution errors, resource-bound/incomplete latency measurements, empty suites,
cleanup errors and report-generation errors remain operational failures.
Alerts verification failures are reportable results when the evaluator completed
with E2E samples; incomplete/error evaluator responses remain operational even
when the native process exits zero. Current LVS native failures describe failed
file/iteration processing rather than a separate threshold-evaluation result;
these and cleanup failures remain operational. None of these adapters changes
native measurements, workloads, pass/fail decisions or KPI thresholds.
