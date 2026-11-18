# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Test query-independent similarity graphs as additional gallery retrieval signals."""

import argparse
import json
from pathlib import Path

import numpy as np

from semantic_experiment import join_order, metrics, normalize, score_ap, strata
from semantic_retrieval import query_features


def graph(embeddings, neighbors, temperature):
    lengths = np.linalg.norm(embeddings, axis=1, keepdims=True).clip(1e-8)
    embeddings = embeddings / lengths
    affinity = embeddings @ embeddings.T
    np.fill_diagonal(affinity, -np.inf)
    top = np.argpartition(affinity, -neighbors, axis=1)[:, -neighbors:]
    pairs = np.arange(len(affinity))[:, None]
    transition = np.zeros_like(affinity)
    weights = affinity[pairs, top]
    weights = np.exp((weights - weights.max(1, keepdims=True)) / temperature)
    transition[pairs, top] = weights / weights.sum(1, keepdims=True)
    return transition


def main(args):
    run = args.run
    labels = np.load(run / "offline-legs/matrices.npz")
    ids, clips = labels["query_ids"], labels["clip_ids"]
    query_by_id = {q["query_id"]: q["query"] for q in json.loads((run / "queries.json").read_text())}
    groups = strata("person_action", query_features([query_by_id[qid] for qid in ids]))
    gallery = json.loads((run / "gallery/gallery.json").read_text())
    video_metadata = np.load(run / "gallery/videos-metadata.npz")
    raw = np.memmap(run / "gallery/videos.f16", mode="r", dtype=np.float16, shape=tuple(gallery["legs"]["videos"]["shape"]))
    embedding = np.empty_like(raw, dtype=np.float32)
    embedding[video_metadata["clip"]] = raw
    embedding = embedding[join_order([x["dataset_id"] for x in gallery["clips"]], clips)]
    vectors = {"cosmos_video": embedding}
    for kind in ("qwen_scene", "qwen_event"):
        with np.load(run / "qwen-semantic" / (kind + ".npz")) as index:
            embedding = np.zeros((len(clips), index["vectors"].shape[1]), dtype=np.float32)
            embedding[index["clip_indices"]] = index["vectors"]
            vectors[kind] = embedding[join_order([x["dataset_id"] for x in gallery["clips"]], clips)]
    with np.load(args.input) as data:
        alignment = np.ix_(join_order(data["query_ids"], ids), join_order(data["clip_ids"], clips))
        base = normalize(data[args.key][alignment], "z")
    relevant = labels["relevant"]
    dev = labels["split"] == "dev"
    trials = []
    contexts = {}
    for name, vector in vectors.items():
        for neighbors in (2, 4, 8, 16):
            for temperature in (.03, .1):
                transition = graph(vector, neighbors, temperature)
                context = normalize(base @ transition.T, "z")
                key = (name, neighbors, temperature)
                contexts[key] = context
                for weight in (0., .1, .25, .4, .6):
                    scores = (1-weight)*base[dev] + weight*context[dev]
                    aps = score_ap(scores, relevant[dev])
                    trials.append((key, weight, aps))
    selected, fused = [], np.empty_like(base)
    for group in np.unique(groups):
        best = max(trials, key=lambda item: item[2][groups[dev] == group].mean())
        key, weight, _ = best
        rows = groups == group
        fused[rows] = (1-weight)*base[rows] + weight*contexts[key][rows]
        selected.append({"group": int(group), "graph": key[0], "neighbors": key[1],
                         "temperature": key[2], "weight": weight})
    report = {"selected": selected, "critic": False, "reranker": False,
              "base": metrics(score_ap(base, relevant), labels["split"], labels["domains"]),
              "fusion": metrics(score_ap(fused, relevant), labels["split"], labels["domains"])}
    args.out.write_text(json.dumps(report, indent=2))
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("run", "input", "out"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--key", default="fused")
    main(parser.parse_args())
