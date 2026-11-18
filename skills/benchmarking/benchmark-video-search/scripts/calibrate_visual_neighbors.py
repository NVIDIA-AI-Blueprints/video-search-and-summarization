# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test gallery-only covariance calibration for visual embedding retrieval."""

import argparse
import json
from pathlib import Path
import sqlite3

import numpy as np

from qwen_semantic_fusion import score_documents
from semantic_experiment import join_order, metrics, normalize, score_ap, strata
from semantic_retrieval import query_features


def unit_norm(values):
    return values / np.linalg.norm(values, axis=-1, keepdims=True).clip(1e-8)


def flatten(document_vectors, query_vectors, amount, ridge):
    center = document_vectors.mean(0)
    documents = document_vectors - center
    _, spectrum, basis = np.linalg.svd(documents, full_matrices=False)
    variance = spectrum ** 2 / len(documents)
    shift = max(float(variance.max()) * ridge, 1e-7)
    scale = (variance + shift) ** (-amount)
    documents = unit_norm((documents @ basis.T) * scale)
    queries = unit_norm((query_vectors @ basis.T) * scale)
    return queries, documents


def main(args):
    run = args.run
    labels = np.load(run / "offline-legs/matrices.npz")
    candidates = np.load(run / "learn-fusion-video-v2/retrieval.npz")
    gallery = json.loads((run / "gallery/gallery.json").read_text())["clips"]
    ids, clip_ids = labels["query_ids"], labels["clip_ids"]
    assert np.array_equal(candidates["query_ids"], ids)
    assert np.array_equal(candidates["clip_ids"], clip_ids)
    gallery_order = join_order([clip["dataset_id"] for clip in gallery], clip_ids)
    base = normalize(candidates["fused"], "z")
    relevant = labels["relevant"]
    dev = labels["split"] == "dev"
    query_lookup = {row["query_id"]: row["query"] for row in json.loads((run / "queries.json").read_text())}
    groups = strata("person_action", query_features([query_lookup[qid] for qid in ids]))
    db_path = run / "qwen-visual-v2/visual-vectors.sqlite"
    with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT clip_index,vector FROM vectors WHERE kind='video' ORDER BY item_index").fetchall()
    if len(rows) != len(gallery):
        raise ValueError("Expected one video vector for every clip")
    indices = np.asarray([row[0] for row in rows])
    documents = np.stack([np.frombuffer(row[1], "<f4") for row in rows])
    queries = np.load(run / "qwen-visual-v2/query-vectors.npy")
    trials = []
    channels = {}
    for amount in (0., .15, .3, .5):
        for ridge in (.03, .12):
            calibrated_queries, calibrated_docs = flatten(documents, queries, amount, ridge)
            clip_scores = score_documents(calibrated_queries, calibrated_docs, indices, len(gallery))[:, gallery_order]
            scores = normalize(clip_scores, "z")
            channels[(amount, ridge)] = scores
            for weight in (0., .1, .25, .5, 1.):
                ap = score_ap((1-weight) * base[dev] + weight * scores[dev], relevant[dev])
                trials.append((amount, ridge, weight, ap))
    selected, fused = [], np.empty_like(base)
    for group in np.unique(groups):
        amount, ridge, weight, _ = max(trials, key=lambda row: row[-1][groups[dev] == group].mean())
        subset = groups == group
        fused[subset] = (1-weight) * base[subset] + weight * channels[(amount, ridge)][subset]
        selected.append({"group": int(group), "amount": amount, "ridge": ridge, "weight": weight})
    report = {"selected": selected,
              "calibrated": metrics(score_ap(fused, relevant), labels["split"], labels["domains"]),
              "original": metrics(score_ap(base, relevant), labels["split"], labels["domains"]),
              "index_fit": "query-independent visual document covariance only"}
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    main(parser.parse_args())
