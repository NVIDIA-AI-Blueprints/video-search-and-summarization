# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Export normalized gallery vectors from the fresh deployment using read-only searches."""

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

import httpx
import numpy as np

RAW = "mdx-raw-2025-01-01"
VIDEO = "mdx-embed-filtered-2025-01-01"
BEHAVIOR = "mdx-behavior-2025-01-01"
CLIPS = 393


def read(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def request(client, method, url, **kwargs):
    response = client.request(method, url, **kwargs)
    response.raise_for_status()
    result = response.json()
    if result.get("timed_out") or result.get("_shards", {}).get("failed"):
        raise RuntimeError(f"Incomplete Elasticsearch response from {url}")
    return result


def signature(client):
    data = request(client, "GET", f"/{RAW},{VIDEO},{BEHAVIOR}/_stats/docs,indexing")
    return {
        name: {
            "uuid": data["indices"][name]["uuid"],
            "docs": data["indices"][name]["primaries"]["docs"]["count"],
            "indexed": data["indices"][name]["primaries"]["indexing"]["index_total"],
            "deleted": data["indices"][name]["primaries"]["indexing"]["delete_total"],
        }
        for name in (RAW, VIDEO, BEHAVIOR)
    }


def documents(client, index):
    scroll = None
    seen = 0
    try:
        page = request(
            client,
            "POST",
            f"/{index}/_search",
            params={"scroll": "5m", "allow_partial_search_results": "false"},
            json={
                "size": 128,
                "sort": ["_doc"],
                "track_total_hits": True,
                "query": {"match_all": {}},
            },
        )
        expected = page["hits"]["total"]["value"]
        while True:
            scroll = page["_scroll_id"]
            hits = page["hits"]["hits"]
            if not hits:
                break
            for hit in hits:
                seen += 1
                yield hit["_source"]
            page = request(
                client,
                "POST",
                "/_search/scroll",
                json={"scroll_id": scroll, "scroll": "5m"},
            )
        if seen != expected:
            raise RuntimeError(f"{index}: exported {seen} of {expected} documents")
    finally:
        if scroll:
            request(client, "DELETE", "/_search/scroll", json={"scroll_id": [scroll]})


def build(es, ingestion, output):
    manifest = read(ingestion)
    clips = sorted(manifest["clips"], key=lambda clip: clip["dataset_id"])
    if not manifest["complete"] or len(clips) != CLIPS:
        raise ValueError("Expected a completed fresh 393-clip ingestion")
    if any(
        len({clip[field] for clip in clips}) != CLIPS
        for field in ("sensor_id", "dataset_id")
    ):
        raise ValueError("Duplicate gallery identities")
    identity = {}
    for ci, clip in enumerate(clips):
        for field in ("sensor_id", "video_id", "video_name"):
            key = clip.get(field)
            if key and identity.setdefault(key, ci) != ci:
                raise ValueError(f"Ambiguous source identity {key!r}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        raise FileExistsError(output)
    with (
        tempfile.TemporaryDirectory(dir=output.parent) as tmp,
        httpx.Client(base_url=es, timeout=120) as client,
    ):
        stage = Path(tmp) / "gallery"
        stage.mkdir()
        start = signature(client)
        legs = {}
        track_ids = {}
        for leg, index, dim in (("frames", RAW, 1152), ("videos", VIDEO, 768)):
            clip_axis, track_axis = [], []
            values = stage / f"{leg}.f16"
            meta = stage / f"{leg}.npz"
            with values.open("wb") as stream:
                for doc in documents(client, index):
                    sid = doc.get("sensorId") or (doc.get("sensor") or {}).get("id")
                    if sid not in identity:
                        raise ValueError(f"Unexpected {index} source {sid!r}")
                    ci = identity[sid]
                    if leg == "frames":
                        rows = [
                            (obj, (obj.get("embedding") or {}).get("vector"))
                            for obj in doc.get("objects", [])
                        ]
                    else:
                        rows = [
                            ({}, value.get("vector"))
                            for value in (doc.get("llm") or {}).get(
                                "visionEmbeddings", []
                            )
                        ]
                    for obj, vector in rows:
                        if vector is None:
                            continue
                        arr = np.asarray(vector, dtype=np.float32)
                        if (
                            arr.shape != (dim,)
                            or not np.isfinite(arr).all()
                            or not (norm := np.linalg.norm(arr)) > 0
                        ):
                            raise ValueError(f"Invalid {leg} vector for clip {ci}")
                        (arr / norm).astype("<f2").tofile(stream)
                        clip_axis.append(ci)
                        if leg == "frames":
                            if obj.get("id") in (None, ""):
                                raise ValueError(
                                    f"Frame crop has no track identity for clip {ci}"
                                )
                            key = (ci, str(obj["id"]))
                            track_axis.append(track_ids.setdefault(key, len(track_ids)))
            if not clip_axis or (leg == "videos" and len(set(clip_axis)) != CLIPS):
                raise ValueError(
                    f"Incomplete {leg} coverage, check source vector availability"
                )
            np.savez(
                meta,
                clip=np.asarray(clip_axis, dtype=np.int32),
                track=np.asarray(track_axis, dtype=np.int32),
            )
            legs[leg] = {
                "shape": [len(clip_axis), dim],
                "files": {p.name: digest(p) for p in (values, meta)},
                "covered_clips": len(set(clip_axis)),
            }
        if signature(client) != start:
            raise RuntimeError("Gallery changed during export")
        (stage / "gallery.json").write_text(
            json.dumps(
                {
                    "signature": start,
                    "ingestion_sha256": digest(ingestion),
                    "legs": legs,
                    "sensor_axis": [clip["sensor_id"] for clip in clips],
                    "clip_axis": [clip["dataset_id"] for clip in clips],
                },
                indent=2,
            )
        )
        stage.rename(output)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--es",
        required=True,
        help="Exact Elasticsearch SDK endpoint from the fresh deployment",
    )
    p.add_argument("--ingestion", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    build(args.es, args.ingestion, args.output)
