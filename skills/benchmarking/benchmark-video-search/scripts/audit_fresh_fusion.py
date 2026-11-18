# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Independently score full fresh rankings and verify benchmark coverage."""

import argparse
import json
from pathlib import Path

import numpy as np


def audit(report, ground_truth):
    history = report["per_query"]
    nquery, nclip = len(ground_truth["query_ids"]), len(ground_truth["clip_ids"])
    if (nquery, nclip) != (6040, 393):
        raise ValueError(f"Unexpected benchmark dimensions {nquery} queries, {nclip} clips")
    recorded_queries = [entry["query_id"] for entry in history]
    if len(recorded_queries) != nquery or set(recorded_queries) != set(ground_truth["query_ids"]):
        raise ValueError("Fresh rankings did not cover the full benchmark exactly once")
    if report["ranking_axis"] != ground_truth["clip_ids"].tolist():
        raise ValueError("Ranked clip axis does not match evaluation corpus")
    if any(report[key] for key in ("query_cache", "critic", "reranker")):
        raise ValueError("Forbidden capability enabled")
    rows = {query_id: i for i, query_id in enumerate(ground_truth["query_ids"])}
    aps, baseline, latency, parts = [], [], [], []
    for entry in history:
        row = rows[entry["query_id"]]
        order = entry["ranking"]
        if len(order) != nclip or sorted(order) != list(range(nclip)):
            raise ValueError(f"Incomplete ranked clip set for {entry['query_id']}")
        positive_ranks = np.flatnonzero(ground_truth["relevant"][row, order]) + 1
        ap = float(np.mean(np.arange(1, len(positive_ranks) + 1) / positive_ranks))
        if abs(ap - entry["ap"]) > 1e-10:
            raise ValueError(f"Independent AP mismatch for {entry['query_id']}")
        aps.append(ap)
        baseline.append(ground_truth["native_ap393"][2, row])
        latency.append(entry["time_s"])
        parts.append(ground_truth["split"][row])
    aps, baseline, latency, parts = map(np.asarray, (aps, baseline, latency, parts))
    if not np.isfinite(latency).all() or np.any(latency <= 0):
        raise ValueError("Invalid recorded latency")
    held = parts == "test"
    return {"queries": nquery, "clips": nclip, "full_mAP": float(aps.mean() * 100),
            "held_out_queries": int(held.sum()), "held_out_mAP": float(aps[held].mean() * 100),
            "held_out_gain_points": float((aps - baseline)[held].mean() * 100),
            "mean_seconds": float(latency.mean()), "p95_seconds": float(np.quantile(latency, .95)),
            "subsecond_mean": bool(latency.mean() < 1), "gap_to_80_points": float(80 - aps.mean() * 100),
            "verified_rankings": True, "critic": False, "reranker": False}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("report", "truth", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    result = audit(json.loads(args.report.read_text()), np.load(args.truth))
    args.out.write_text(json.dumps(result, indent=2))
    print(json.dumps(result))
