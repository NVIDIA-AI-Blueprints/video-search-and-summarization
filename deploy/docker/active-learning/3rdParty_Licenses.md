# Third-party software used by the DEFT AOI active-learning deployment

This directory contains no third-party source code. The Compose files reference the
container images below, which the operator pulls unmodified from their upstream
registries at deploy time; NVIDIA does not redistribute them. The helper scripts and
tests use the Python packages below. Each component is governed by its own license.

## Container images

| Component | Version | License | License link |
|---|---|---|---|
| Apache Kafka (`apache/kafka`) | 4.1.1 | Apache-2.0 | https://github.com/apache/kafka/blob/4.1.1/LICENSE |
| Confluent Kafka tools (`confluentinc/cp-kafka`) | 8.2.0 | Apache-2.0 (Kafka) and Confluent Community License (Confluent packaging) | https://www.confluent.io/confluent-community-license/ |
| SeaweedFS (`chrislusf/seaweedfs`) | 4.40 | Apache-2.0 | https://github.com/seaweedfs/seaweedfs/blob/4.40/LICENSE |
| AWS CLI v2 (`amazon/aws-cli`) | 2.36.9 | Apache-2.0 | https://github.com/aws/aws-cli/blob/2.36.9/LICENSE.txt |
| MLflow (`ghcr.io/mlflow/mlflow`) | v3.6.0 | Apache-2.0 | https://github.com/mlflow/mlflow/blob/v3.6.0/LICENSE.txt |
| MongoDB Community Server (`mongo`) | 7.0.25 | SSPL-1.0 | https://github.com/mongodb/mongo/blob/r7.0.25/LICENSE-Community.txt |
| Redis (`redis`) | 8.10.3-alpine | RSALv2 or SSPLv1 or AGPLv3 | https://redis.io/legal/licenses/ |
| HAProxy (`haproxy`) | 3.4.7-alpine | GPL-2.0-or-later and LGPL-2.1-only | https://github.com/haproxy/haproxy/blob/master/LICENSE |
| Elasticsearch (`docker.elastic.co/elasticsearch/elasticsearch`) | 9.3.3 | Elastic License 2.0 (default distribution; source also AGPL-3.0 or SSPL-1.0) | https://github.com/elastic/elasticsearch/blob/v9.3.3/LICENSE.txt |
| Kibana (`docker.elastic.co/kibana/kibana`) | 9.3.3 | Elastic License 2.0 (default distribution; source also AGPL-3.0 or SSPL-1.0) | https://github.com/elastic/kibana/blob/v9.3.3/LICENSE.txt |
| Logstash (`docker.elastic.co/logstash/logstash`) | 9.3.3 | Elastic License 2.0 (default distribution; OSS core Apache-2.0) | https://github.com/elastic/logstash/blob/v9.3.3/LICENSE.txt |
| Alpine Linux (`alpine`) | 3.23.4 | MIT (image) and GPL-2.0-only (BusyBox) and MIT (musl) | https://github.com/alpinelinux/docker-alpine/blob/master/LICENSE |
| BusyBox (`busybox`) | 1.37.0 | GPL-2.0-only | https://www.busybox.net/license.html |

## Python packages

| Component | Version | License | License link |
|---|---|---|---|
| PyYAML | 6.0.2 (installed in the Data Flywheel image; used by `render_config.py` and the tests) | MIT | https://github.com/yaml/pyyaml/blob/main/LICENSE |
| pytest | 9.1.1 (test runner, run with `uvx`) | MIT | https://github.com/pytest-dev/pytest/blob/9.1.1/LICENSE |

The NVIDIA service images (`nvcr.io/0691049440816435/mdx/*`) and the NVIDIA TAO
Toolkit container (`nvcr.io/nvidia/tao/tao-toolkit`) are retrieved from NGC and are
governed by their own NVIDIA terms.
