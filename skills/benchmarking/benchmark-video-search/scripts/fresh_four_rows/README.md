<!--
SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
SPDX-License-Identifier: Apache-2.0
-->

# Fresh full393 evaluation on fusion-search-2011

Run after the new instance has completed ingestion. Use the VSS SDK environment
with `numpy`, `httpx`, and `torch` available. Select a GPU with enough free
memory for the normalized float32 frame and video matrices. The default
`cuda:1` and LLM URL are in `run-config.json`. Confirm the deployed LLM URL and
model ID and select the device before qualification. The historical profile
used the Cosmos model ID in the config and the deployment's RTVI-CV SigLIPv2
endpoint. The operator should confirm model identity during deployment setup.

```bash
export VSS_SDK_REPO=/home/ubuntu/search/vss/agentic-fusion-search/repo
export VSS_PYTHON="$VSS_SDK_REPO/libs/vss/.venv/bin/python"
export VSS_RUN=/home/ubuntu/search/vss/agentic-fusion-search/runs/20261121-0553-four-rows
export VSS_GT=/home/ubuntu/search/vss/agentic-fusion-search/inputs/full393-v1.1.2/gt/queries_gt.json
export VSS_CONFIG_HOME=/path/to/fresh/cli-config
export VSS_INGESTION=/path/to/fresh/ingestion.json
export VSS_ES=http://host:port/elasticsearch-mount  # exact SDK Elasticsearch endpoint
harness="$VSS_SDK_REPO/skills/benchmarking/benchmark-video-search/scripts/fresh_four_rows/run.sh"

"$harness" prepare
"$harness" gallery
"$harness" qualify
"$harness" run
"$harness" score
```

`VSS_EVAL_CONFIG` can point to a run-local copy of `run-config.json` for
deployment endpoint or device changes. Use a clean source checkout. `prepare`
projects the canonical GT into a text-only file. `gallery` reads
`mdx-raw-2025-01-01` and `mdx-embed-filtered-2025-01-01` via Elasticsearch scrolls
and checks these and the behavior index generation before and after.
The completed ingestion JSON needs `complete: true` and 393 `clips` with
`dataset_id` and `sensor_id`. Optional `video_id` and `video_name` are source
aliases used only to build the gallery. The exported external directory
contains normalized little-endian float16 row-major matrices
`frames.f16` (1152 columns) and `videos.f16` (768 columns), each with a metadata
NPZ. Its `clip` column references the gallery axis. The frame `track` column
uses dense IDs for the pair (clip index, indexed object ID). This is a
two-leg export designed for the new harness. It needs access to the indexed
vectors in Elasticsearch document sources.

`qualify` runs three independent synthetic probes per row, requires both routes
on the routed rows, checks ranking validity and the live index signature, and
writes `results/qualification.json` with the input and code fingerprint.
Gallery/model load and warmups are outside measured query timers. The timer
covers live routing and rewrite where applicable, embedding, retrieval, and
response serialization. Per-query failures retry from scratch with backoff.
The latency is for the successful attempt and the report counts retries.
The three baseline rows use the native VSS SDK and its native retrieval and
ranking depth. The fusion row uses exact local scoring over 393 clips. The
report includes the actual number of unique returned clips per row.

Rows run serially and each query is serial within its row. `run ROW` selects
a single row and resumes its SQLite checkpoint. `score ROW` scores an individual
completed row. Use `run` with no row after an interruption to resume all rows
and `score` with no row for `results/comparison.json`.

| Row argument | Retrieval | Prior overall mAP |
| --- | --- | ---: |
| `forced-cosmos` | Original query, forced CosmosEmbed1 SDK | |
| `forced-siglip-frames` | Original photo wrapper, forced SigLIPv2 exact frames SDK | |
| `faithful-routed90` | V1 faithful rewrite, SigLIPv2 `track_lme0.005`, original CosmosEmbed1 query, per-leg z-score, 90% video on embed route and 10% video on attribute route | 58.8068% |
| `person-state-photo` | Original person-state routing, original Cosmos text or original photo wrapper with exact frames SDK | 57.1915% |

The independent scorer uses GT only after capture. It computes clip AP@393
from ordered unique clip IDs and reports PAS, Event, and overall mAP and
warm latency. Historical figures are references for comparison.
