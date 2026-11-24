# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Gate native PAS clip mAP against Direct TAO FP32 on the exact PhysicalAI cohort."""

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from statistics import mean

from flows.clip_metrics import gallery_sensors, score_query


@dataclass(frozen=True)
class Reference:
    queries: int
    clips: int
    positive_pairs: int
    clip_map: float  # Full-precision fraction from Chris's clip/overall CSV row.
    cohort_sha256: str
    gallery_sha256: str


REFERENCES = {
    "full": Reference(
        2316,
        383,
        123710,
        0.5608628813152314,
        "5693ab57c1b1fddbc28d0b37f36fe53763d4aa872921fc2e08e1294b8babffce",
        "b52be65e092f847ff4bc6bf2727cdc1ac227b2b8cec4b3c0db6ed30e3bf4047f",
    ),
    "subset": Reference(
        189,
        80,
        1812,
        0.6638944280948211,
        "fd9810269b3b24afd09be73981067bc8088162e5b0abe37c4f82c648598ec8ca",
        "9a3e3a236f3613bd3aa3d794f2295a011281850564ea520ebc7332e75dafe50c",
    ),
}

DIRECT_RUN = "20261122-0537-chris-pas-reproduction"
QUALIFICATION = "20261123-1424-native-pas-followup/qualification40-retry"
NATIVE_INPUTS = "20261122-0646-native-pooled-routing"
NATIVE_ROW = "forced-native-attribute-pooled14"
MODE = "attribute-only"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def read_json(path):
    return json.loads(path.read_bytes())


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def canonical_sha256(value):
    return sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
    )


def cohort_digest(queries):
    return canonical_sha256(
        sorted(
            (
                q["query_id"],
                q["query"],
                q["query_domain"],
                q["resolved_attributes"],
                sorted(q["frame_supported_track_uids"]),
                sorted(q["relevant_clip_ids"]),
            )
            for q in queries
        )
    )


def gallery_digest(clips):
    return canonical_sha256(
        sorted((c["dataset_id"], c["filename"], c["sha256"]) for c in clips)
    )


def check_cohort(queries, reference):
    require(
        len(queries) == reference.queries
        and cohort_digest(queries) == reference.cohort_sha256,
        "PAS cohort differs from Direct TAO query IDs, text, or frame-supported positives",
    )


def comparison(split, measured_map, source):
    reference = REFERENCES[split]
    return {
        "status": "target_met" if measured_map >= reference.clip_map else "shortfall",
        "source": source,
        "cohort": split,
        "queries": reference.queries,
        "gallery_clips": reference.clips,
        "positive_query_clip_pairs": reference.positive_pairs,
        "metric": "full_clip_mAP_percent",
        "measured_percent": 100 * measured_map,
        "target_percent": 100 * reference.clip_map,
        "delta_pp": 100 * (measured_map - reference.clip_map),
    }


def check_capture(run_dir, manifest_path, split):
    reference = REFERENCES[split]
    depth = reference.clips
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    clips = manifest["clips"]
    sensors = gallery_sensors(clips)
    require(
        manifest.get("complete") is True
        and all(
            c.get("success") is not False and c.get("phase", "complete") == "complete"
            for c in clips
        ),
        "Ingestion manifest must describe a complete gallery",
    )
    require(
        len(sensors) == depth and gallery_digest(clips) == reference.gallery_sha256,
        "Ingestion gallery differs from the pinned clip IDs and media hashes",
    )
    queries = read_json(run_dir / "queries.json")["queries"]
    check_cohort(queries, reference)
    identity = read_json(run_dir / "identity.json")
    receipt = read_json(run_dir / "complete.json")
    ks = identity["top_k_values"]
    require(
        identity.get("attribute_gallery") == "native-index"
        and identity["gallery"] == depth
        and identity["queries"] == reference.queries
        and identity["query_ids"] == [q["query_id"] for q in queries]
        and sha256(manifest_bytes) in identity["input_sha256"].values(),
        "Run identity does not bind the native gallery, ingestion manifest and query cohort",
    )
    require(
        receipt.get("all_modes_complete") is True
        and receipt.get("registered_gallery_unchanged") is True
        and receipt["queries_per_mode"] == reference.queries
        and receipt["modes"] == identity["modes"]
        and MODE in receipt["modes"]
        and receipt["top_k_values"] == ks
        and depth in ks
        and receipt["execution_backend"] == identity["execution_backend"]
        and receipt["measured_retrieval_calls"]
        == reference.queries * len(ks) * len(receipt["modes"]),
        "Run is missing a completed full-depth native attribute evaluation",
    )
    capture_dir = run_dir / "captures" / MODE
    if identity["multi_k"]:
        capture_dir /= f"top-k-{depth}"
    names = {f"{q['query_id']}.json" for q in queries}
    require(
        {path.name for path in capture_dir.glob("*.json")} == names,
        "Missing or foreign query captures",
    )
    ap, ap10 = [], []
    depths = Counter()
    for query in queries:
        qid = query["query_id"]
        capture = read_json(capture_dir / f"{qid}.json")
        payload = capture["payload"]
        require(
            capture["query_id"] == qid
            and capture["stage"] == "measured"
            and capture["path"] == "attribute"
            and capture["execution_backend"] == identity["execution_backend"]
            and type(capture["exit_code"]) is int
            and capture["exit_code"] == 0
            and isinstance(capture["data"], list)
            and capture["k"] == payload["top_k"] == depth
            and payload["attributes"] == [query["query"]]
            and payload["source_type"] == "video_file"
            and not payload.get("video_sources")
            and all(
                payload.get(key) == identity["scope"][key]
                for key in ("timestamp_start", "timestamp_end")
            ),
            f"Capture {qid} differs from the measured original-text attribute request",
        )
        row = score_query(query, capture["data"], sensors, k=depth)
        ap.append(row[f"ap_at_{depth}"])
        depths[row["unique_clips"]] += 1
        ap10.append(score_query(query, capture["data"], sensors, k=10)["ap_at_10"])
    report = comparison(split, mean(ap), "native_attribute_captures")
    report["diagnostics"] = {
        "clip_mAP_at_10_min_R_10_percent": 100 * mean(ap10),
        "returned_clip_depths": dict(sorted(depths.items())),
    }
    return report


def direct_queries(path):
    # Chris's JSONL retains the released clip labels. His scorer maps the
    # frame-supported tracks back to clips before scoring.
    queries = [json.loads(line) for line in path.read_bytes().splitlines()]
    for query in queries:
        query["relevant_clip_ids"] = sorted(
            {uid.rsplit("::", 1)[0] for uid in query["frame_supported_track_uids"]}
        )
    return queries


def frozen_gallery(runs_root, protocol):
    gallery_dir = (runs_root / QUALIFICATION).with_name("full-gallery")
    frozen_bytes = (gallery_dir / "frozen-gallery.json").read_bytes()
    require(
        sha256(frozen_bytes) == protocol["gallery_manifest_sha256"],
        "Gallery does not match the capture protocol",
    )
    manifest_bytes = (gallery_dir / "manifest.json").read_bytes()
    require(
        sha256(manifest_bytes) == json.loads(frozen_bytes)["sha256"]["manifest.json"],
        "Media manifest does not match the frozen gallery",
    )
    clips = [
        {"dataset_id": c["clip_id"], "filename": Path(c["release_path"]).name, "sha256": c["release_sha256"]}
        for c in json.loads(manifest_bytes)
    ]
    require(
        gallery_digest(clips) == REFERENCES["full"].gallery_sha256,
        "Gallery differs from the pinned clip IDs and media hashes",
    )
    return {clip["dataset_id"] for clip in clips}


def check_frozen_rankings(runs_root, run_dir):
    """Independently rescore the SDK SQLite capture on the frozen native gallery."""
    reference = REFERENCES["full"]
    queries = direct_queries(runs_root / DIRECT_RUN / "tao-fp32-full-scores/frame_supported_ground_truth.jsonl")
    check_cohort(queries, reference)
    protocol = read_json(run_dir / "protocol.json")
    require(protocol["queries"] == reference.queries, "Full-cohort capture required")
    submitted = (runs_root / NATIVE_INPUTS / f"{NATIVE_ROW}-queries.json").read_bytes()
    require(sha256(submitted) == protocol["query_sha256"], "Input query file hash mismatch")
    positives = {row["query_id"]: set(row["relevant_clip_ids"]) for row in queries}
    require(
        {row["query_id"]: row["query"] for row in json.loads(submitted)}
        == {row["query_id"]: row["query"] for row in queries},
        "Submitted query IDs or original texts differ from Direct TAO",
    )
    clips = frozen_gallery(runs_root, protocol)
    path = (run_dir / "captures.sqlite").resolve().as_uri() + "?mode=ro"
    aps = {}
    with closing(sqlite3.connect(path, uri=True)) as database:
        for key, payload in database.execute("SELECT query_id, payload FROM captures"):
            ranking = json.loads(payload)["ranking"]
            require(key not in aps and key in positives, "Duplicate or foreign query capture")
            require(
                len(ranking) == len(clips) and {clip for clip, _ in ranking} == clips
                and all(math.isfinite(score) for _, score in ranking),
                f"Invalid complete ranking for {key}",
            )
            ranks = [i for i, (clip, _) in enumerate(ranking, 1) if clip in positives[key]]
            aps[key] = sum(hit / rank for hit, rank in enumerate(ranks, 1)) / len(positives[key])
    require(aps.keys() == positives.keys(), "Missing query captures")
    return comparison("full", mean(aps.values()), "frozen_native_sdk_rankings")


def archived_full(runs_root):
    """Check the retained full-run receipts when the raw rankings are unavailable."""
    queries = direct_queries(
        runs_root / DIRECT_RUN / "tao-fp32-full-scores/frame_supported_ground_truth.jsonl"
    )
    reference = REFERENCES["full"]
    check_cohort(queries, reference)
    pins = {
        "score.json": "a45ee0b607aab985994038cd58abd0aa41b77c8613ac7374dd5872eb50e344d7",
        "per-query-ap.json": "a0e69b8f11213ccd62bf60fbbb4dc07ac22d1bca66eb3437e04ce270fd85d256",
        "independent-score.json": "b4c4250fc5dae5ee8b54d88abb9fe59488c9aee1315566f6f7cab2b0bee8fdb5",
        "protocol.json": "c85a899f29f6065db341176b967de104d6b402844d3956ac7411200ed0ef3011",
    }
    files = {}
    for name, digest in pins.items():
        data = (runs_root / QUALIFICATION / name).read_bytes()
        require(sha256(data) == digest, f"Archived {name} changed")
        files[name] = json.loads(data)
    frozen_gallery(runs_root, files["protocol.json"])
    scores = files["per-query-ap.json"]
    require(scores.keys() == {q["query_id"] for q in queries}, "Archived query IDs differ")
    measured = mean(scores.values())
    summary = files["score.json"]
    require(
        summary["queries"] == reference.queries
        and summary["depths"] == {str(reference.clips): reference.queries}
        and not summary["unreturned_clip_counts"]
        and math.isclose(measured, summary["clip_mAP_percent"], rel_tol=0, abs_tol=1e-12)
        and math.isclose(
            measured,
            files["independent-score.json"]["new_mAP_percent"],
            rel_tol=0,
            abs_tol=1e-12,
        ),
        "Archived per-query AP, coverage or independent score disagrees with the receipt",
    )
    return comparison("full", measured / 100, QUALIFICATION)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    capture = commands.add_parser("capture", help="Rescore a completed run_raw_clip_eval.py run")
    capture.add_argument("--cohort", choices=REFERENCES, required=True)
    capture.add_argument("--run-dir", type=Path, required=True)
    capture.add_argument("--ingestion-manifest", type=Path, required=True)
    archive = commands.add_parser("archived-full", help="Check the pinned 383-clip receipts")
    archive.add_argument("--runs-root", type=Path, required=True)
    rankings = commands.add_parser("frozen-rankings", help="Rescore a complete frozen 383-clip SDK capture")
    rankings.add_argument("--runs-root", type=Path, required=True)
    rankings.add_argument("--run-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.command == "capture":
            report = check_capture(args.run_dir, args.ingestion_manifest, args.cohort)
        elif args.command == "frozen-rankings":
            report = check_frozen_rankings(args.runs_root, args.run_dir)
        else:
            report = archived_full(args.runs_root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as exc:
        parser.exit(2, f"PAS parity evidence invalid: {exc}\n")
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["status"] == "target_met" else 1


if __name__ == "__main__":
    raise SystemExit(main())
