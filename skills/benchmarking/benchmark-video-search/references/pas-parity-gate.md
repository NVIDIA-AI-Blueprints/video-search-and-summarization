<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->
<!-- SPDX-License-Identifier: Apache-2.0 -->

# Native PAS parity gate

The gate uses Chris’s PhysicalAI v1.1.2 Direct TAO FP32 clip mAP as the
minimum score for each frame-supported PAS cohort. It compares the full
precision `clip,overall` value from `summary_metrics.csv`.

| Cohort | Queries | Clips | Positive query–clip pairs | Direct TAO FP32 full clip mAP |
|---|---:|---:|---:|---:|
| Full | 2,316 | 383 | 123,710 | 56.08628813152314% |
| Subset | 189 | 80 | 1,812 | 66.38944280948212% |

The gate checks the exact PAS query IDs and text, resolved attributes,
frame-supported positive tracks, and positive clip IDs. It also checks the
ingestion manifest’s clip IDs, filenames, and release media hashes. The raw
Direct TAO ground-truth JSONL retains the released `relevant_clip_ids`. Its
scorer derives the scored clips from the frame-supported tracks. Use the
checkout’s reference builder for the same mapping in VSS.

## Gate a native capture

From the repo root, set `DATASET` to the extracted PhysicalAI release for the
selected cohort, `RUN` to a new output location, and `INGESTION` to the
completed native ingestion manifest for the exact cohort gallery. For the full
cohort, use the 383 IDs listed in
`20261123-1424-native-pas-followup/full-gallery/scorer-gallery.json` as the
gallery in `additional_gt/clips_gt.json` before preparing the reference and
ingesting. If the extracted release has 393 clips, make that gallery view in
a copy of the evaluation metadata while retaining the released PAS query
and track annotations. For the subset, use the released 80-clip gallery.
See [native reproduction](pas-native-reproduction.md) for workspace
preparation, ingestion and the native evaluation profile.

```bash
SCRIPTS=skills/benchmarking/benchmark-video-search/scripts
PYTHON=libs/vss/.venv/bin/python
RUNS="$HOME/src/vss/agentic-fusion-search/runs"
COHORT=full  # or subset
DIRECT="$RUNS/20261122-0537-chris-pas-reproduction/tao-fp32-${COHORT}-scores"

"$PYTHON" "$SCRIPTS/prepare_physicalai_pas_reference.py" \
  --dataset-root "$DATASET" --output-dir "$RUN/reference" \
  --ground-truth "$DIRECT/frame_supported_ground_truth.jsonl"
"$PYTHON" "$SCRIPTS/run_raw_clip_eval.py" --dataset-root "$RUN/reference" \
  --ingestion-manifest "$INGESTION" --output-dir "$RUN/native" \
  --execution-backend sdk --modes attribute-only --full-gallery
"$PYTHON" "$SCRIPTS/check_pas_parity.py" capture --cohort "$COHORT" \
  --run-dir "$RUN/native" --ingestion-manifest "$INGESTION"
```

The gate uses the completed run’s original-text, native attribute captures
at gallery depth. It recomputes AP from ranked hits with the existing clip
scorer, which collapses duplicate clip hits and keeps every labeled positive
in the full-AP denominator, including missed clips. JSON includes the
measured mAP, target and delta in percentage points. Returned depth and
clip mAP@10 with denominator `min(R,10)` are diagnostics. Exit codes are
`0` for target met or exceeded, `1` for a measured shortfall and `2` for
invalid or missing evidence. The gate reuses the benchmark’s existing Python
environment and offline scorer.

The pooled SDK benchmark uses the pinned 383-clip native gallery and
frozen frame cache. It embeds both the original text and its photo
template, applies the fixed gallery-mean correction, and combines
independent clip scores from top-40 and top-5 track frame pooling.
`frozen-rankings` independently scores its complete clip rankings.
The capture uses live RT-CV text embeddings and has no critic or reranker.

```bash
export PYTHONPATH="$PWD/libs/vss/core/src:$PWD/libs/vss/cli/src"
"$PYTHON" "$SCRIPTS/run_pooled_pas.py" --runs-root "$RUNS" \
  "$RUNS/20261123-1424-native-pas-followup/full-gallery/frozen-gallery.json" \
  "$RUN/matched-pas" --concurrency 6
"$PYTHON" "$SCRIPTS/check_pas_parity.py" frozen-rankings \
  --runs-root "$RUNS" --run-dir "$RUN/matched-pas"
```

## Retained evidence

The full-gallery qualification returned 383 clips for every query and
scored **55.74648914512193%**, **0.33979898640121 percentage points below**
Direct TAO FP32. The local copy contains the qualification protocol,
per-query AP and independent score receipts. The command below checks their
hashes, frozen gallery and query IDs, and recomputes the mean from those AP
values. Rank-level rescoring requires the original capture database.

```bash
"$PYTHON" "$SCRIPTS/check_pas_parity.py" archived-full --runs-root "$RUNS"
# Expected exit 1 and status "shortfall".
VSS_PAS_EVIDENCE_ROOT="$RUNS" "$PYTHON" -m unittest discover \
  -s "$SCRIPTS/tests" -p test_pas_parity_gate.py -v
```

Both Direct TAO targets and per-query relevance counts are verified against
`20261122-0537-chris-pas-reproduction/tao-fp32-{full,subset}-scores`. The
qualified result comes from
`20261123-1424-native-pas-followup/qualification40-retry`.

Earlier and alternate protocols provide diagnostic context:

- `20261123-0519-native-siglip-parity/results/top40_center-8` scored
  55.85007310007653% with 379 returned clips per query. Its snapshot counterpart
  scored 55.85007392860874%. The two runs used the earlier indexed gallery.
- On the 80-clip gallery, the retained
  `fusion-search-improvements/runs/20261104-1949-frames-only-rows600` forced
  attribute captures use the photo-prefixed search and return 79 clips for
  each of the 189 reference queries. The test rescores those real captures
  at **65.45780756374555%** full clip mAP using the exact subset positives.
  A completed original-text native subset capture is still needed to
  measure that profile against the pinned subset target.
