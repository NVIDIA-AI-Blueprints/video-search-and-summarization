# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Extract immutable exported gallery vectors for isolated fusion experiments.

No ground truth is read. Dataset identifiers are retained only as evaluation
join keys; inference uses integer clip indices and embedding vectors.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import time

import numpy as np


def rows(path):
    with gzip.open(path, "rt") as stream:
        for line in stream:
            yield json.loads(line)["_source"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    ingestion = json.loads((args.campaign / "improved/ingestion.json").read_text())
    clips = sorted(ingestion["clips"], key=lambda x: x["dataset_id"])
    identities = {}
    for index, clip in enumerate(clips):
        for field in ("sensor_id", "video_id", "video_name"):
            identities[clip[field]] = index
    backup = args.campaign / "recovery-20261113-ilm/index-backup"
    provenance = {}
    track_ids = {}
    for name, stem, dimensions in (("frames", "mdx-raw", 1152), ("tracks", "mdx-behavior", 1152), ("videos", "mdx-embed-filtered", 768)):
        path = next(backup.glob(stem + "*.jsonl.gz"))
        count, missing = 0, 0
        clip_indices, tracks, timestamps, confidence, areas = [], [], [], [], []
        started = time.perf_counter()
        with (args.output / f"{name}.f16").open("wb") as stream:
            for doc in rows(path):
                source = doc.get("sensorId") or doc.get("sensor", {}).get("id")
                if source not in identities:
                    raise ValueError(f"Unmapped gallery source: {source}")
                ci = identities[source]
                if name == "frames":
                    objects = [(o.get("embedding", {}).get("vector"), o) for o in doc.get("objects", [])]
                elif name == "tracks":
                    emb = doc.get("embeddings", [])
                    objects = [(emb[0].get("vector") if emb else None, doc.get("object", {}))]
                else:
                    objects = [(v.get("vector"), {}) for v in doc.get("llm", {}).get("visionEmbeddings", [])]
                for vector, obj in objects:
                    if vector is None:
                        missing += 1
                        continue
                    arr = np.asarray(vector, dtype=np.float32)
                    if arr.shape != (dimensions,) or not np.isfinite(arr).all():
                        raise ValueError(f"Invalid vector in {name}")
                    norm = np.linalg.norm(arr)
                    if norm <= 0:
                        raise ValueError("Zero vector")
                    (arr / norm).astype(np.float16).tofile(stream)
                    clip_indices.append(ci)
                    key = (ci, str(obj.get("id", "")))
                    tracks.append(track_ids.setdefault(key, len(track_ids)))
                    timestamps.append(doc.get("timestamp", ""))
                    confidence.append(float(obj.get("confidence", 1)))
                    bb = obj.get("bbox", {})
                    areas.append(max(0, bb.get("rightX", 0) - bb.get("leftX", 0)) * max(0, bb.get("bottomY", 0) - bb.get("topY", 0)))
                    count += 1
        np.savez(args.output / f"{name}-metadata.npz", clip=np.asarray(clip_indices, dtype=np.int32), track=np.asarray(tracks, dtype=np.int32), confidence=np.asarray(confidence, dtype=np.float32), area=np.asarray(areas, dtype=np.float32), timestamp=np.asarray(timestamps))
        provenance[name] = {"shape": [count, dimensions], "dtype": "float16", "normalised": True, "archive": str(path), "archive_sha256": hashlib.file_digest(path.open("rb"), "sha256").hexdigest(), "missing_vectors": missing, "extract_s": time.perf_counter() - started}
        print(json.dumps({"complete": name, **provenance[name]}), flush=True)
    (args.output / "gallery.json").write_text(json.dumps({"clips": [{"dataset_id": c["dataset_id"], "video_name": c["video_name"], "sensor_id": c["sensor_id"]} for c in clips], "legs": provenance, "track_count": len(track_ids), "ground_truth_used": False}, indent=2))


if __name__ == "__main__":
    main()
