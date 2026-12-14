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

`runtime_cleanup.py` provides the Alerts adapter with standard-library-only cleanup
of registered private per-run directories under `/tmp/benchmark`. The runner
creates a private parent if missing. On hosts with multiple benchmark users,
the parent can be provisioned as a root-owned sticky directory (mode `1777`).
It validates a private ownership record,
directory inode/device, and marker; checks container bind references and host
mounts; and uses a bounded `sudo -n` retry only when ordinary removal is denied.
A read-only bind of the host root used for monitoring does not block cleanup.
It never prunes containers or volumes, follows directory symlinks, or deletes
shared data. Permission failures include ownership metadata in the cleanup receipt.
The internal lifecycle guard retains a versioned copy for later recovery, so a
previous checkout is not required. Existing unregistered leftovers are not adopted.
An older session with the original helper can still hit the monitoring-mount
blocker. During maintenance, run the reviewed updated helper against that
session's original registry as the Jenkins agent user, using the original
execution ID and Docker access. Leave the pinned helper and lifecycle metadata
in place so Jenkins can reconcile the session on its next reservation.
