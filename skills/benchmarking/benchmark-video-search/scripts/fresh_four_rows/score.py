# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prepare text-only inputs and independently score archived rankings against labels."""

import argparse
import hashlib
import json
import math
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import mean, quantiles

ROWS = (
    "forced-cosmos",
    "forced-siglip-frames",
    "faithful-routed90",
    "person-state-photo",
)


def load(path):
    return json.loads(path.read_text())


def save(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    temp.replace(path)


def labels(path):
    gt = load(path)["queries"]
    if Counter(q["query_domain"] for q in gt) != {"pas": 3000, "event": 3040}:
        raise ValueError("Unexpected dataset or domain counts")
    if len({q["query_id"] for q in gt}) != len(gt):
        raise ValueError("Duplicate query IDs")
    return gt


def project(gt):
    return [{"query_id": q["query_id"], "query": q["query"]} for q in gt]


def average_precision(ranking, relevant):
    hit_count = 0
    precision = 0.0
    for rank, clip in enumerate(ranking, 1):
        if clip in relevant:
            hit_count += 1
            precision += hit_count / rank
    return precision / len(relevant)


def metrics(records):
    times = [x["elapsed_s"] for x in records]
    percentiles = quantiles(times, n=100, method="inclusive")
    return {
        "queries": len(records),
        "mAP393_percent": 100 * mean(x["ap393"] for x in records),
        "mean_latency_s": mean(times),
        "p50_latency_s": percentiles[49],
        "p95_latency_s": percentiles[94],
        "mean_routing_s": mean(x["routing_s"] for x in records),
        "mean_rewrite_s": mean(x["rewrite_s"] for x in records),
        "mean_unique_clips": mean(x["depth"] for x in records),
        "min_unique_clips": min(x["depth"] for x in records),
        "retried_queries": sum(x["attempts"] > 1 for x in records),
        "routes": dict(Counter(x["route"] for x in records)),
    }


def score(gt, gallery, queries, out, only):
    if load(queries) != project(gt):
        raise ValueError("Text-only inputs differ from ground truth query IDs or text")
    manifest = load(gallery)
    axis = manifest["clip_axis"]
    if len(axis) != 393 or len(set(axis)) != len(axis):
        raise ValueError("Invalid clip axis")
    by_id = {q["query_id"]: q for q in gt}
    targets = {qid: set(q["relevant_clip_ids"]) for qid, q in by_id.items()}
    if any(not ids or not ids <= set(axis) for ids in targets.values()):
        raise ValueError("Ground truth clips differ from the gallery")
    qualification = load(out / "qualification.json")
    protocol = qualification["protocol"]
    pin = hashlib.sha256(json.dumps(protocol, sort_keys=True).encode()).hexdigest()
    for path, key in ((gallery, "gallery_sha256"), (queries, "queries_sha256")):
        if hashlib.sha256(path.read_bytes()).hexdigest() != protocol[key]:
            raise ValueError(f"Scoring input does not match qualification: {path}")
    summaries = {}
    for row in ROWS if not only else (only,):
        folder = out / row
        receipt = load(folder / "complete.json")
        if (
            receipt["queries"] != len(gt)
            or receipt["gallery"] != manifest["signature"]
            or receipt["pin"] != pin
        ):
            raise ValueError(f"Invalid completion receipt for {row}")
        records = {}
        with closing(
            sqlite3.connect(
                (folder / "captures.sqlite").resolve().as_uri() + "?mode=ro", uri=True
            )
        ) as db:
            if db.execute("SELECT pin FROM identity WHERE id=1").fetchone() != (pin,):
                raise ValueError(f"Capture identity differs for {row}")
            for qid, payload in db.execute("SELECT query_id, payload FROM captures"):
                data = json.loads(payload)
                ranking = data["ranking"]
                indexes = [item[0] for item in ranking]
                if (
                    not indexes
                    or len(set(indexes)) != len(indexes)
                    or not all(type(i) is int and 0 <= i < len(axis) for i in indexes)
                    or not all(math.isfinite(item[1]) for item in ranking)
                    or (row == "faithful-routed90" and len(indexes) != len(axis))
                ):
                    raise ValueError(f"Invalid ranking {row}/{qid}")
                for key in ("elapsed_s", "routing_s", "rewrite_s"):
                    if (
                        not math.isfinite(data[key])
                        or data[key] < 0
                        or data[key] > data["elapsed_s"]
                    ):
                        raise ValueError(f"Invalid latency {row}/{qid}")
                records[qid] = {
                    key: data[key]
                    for key in (
                        "elapsed_s",
                        "routing_s",
                        "rewrite_s",
                        "attempts",
                        "route",
                    )
                }
                records[qid].update(
                    ap393=average_precision([axis[i] for i in indexes], targets[qid]),
                    depth=len(indexes),
                    domain=by_id[qid]["query_domain"],
                )
        if set(records) != set(by_id):
            raise ValueError(f"Capture query set differs for {row}")
        summaries[row] = {
            domain: metrics(
                [
                    x
                    for x in records.values()
                    if domain == "overall" or x["domain"] == domain
                ]
            )
            for domain in ("overall", "pas", "event")
        }
        save(folder / "per-query-scores.json", records)
        save(folder / "scores.json", summaries[row])
    report = {
        "gallery": manifest["signature"],
        "independent_rescore_passed": True,
        "rows": summaries,
    }
    if not only:
        save(out / "comparison.json", report)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("prepare", "score"))
    p.add_argument("--gt", type=Path, required=True)
    p.add_argument("--queries", type=Path, required=True)
    p.add_argument("--gallery", type=Path, help="Path to gallery.json")
    p.add_argument("--out", type=Path)
    p.add_argument("--row", choices=ROWS)
    args = p.parse_args()
    gt = labels(args.gt)
    if args.action == "prepare":
        save(args.queries, project(gt))
    else:
        if args.gallery is None or args.out is None:
            p.error("score needs --gallery and --out")
        score(gt, args.gallery, args.queries, args.out, args.row)
