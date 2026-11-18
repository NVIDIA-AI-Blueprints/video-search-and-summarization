# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Embed query-independent catalogue text and evaluate full-gallery fusion."""

import argparse
import json
from pathlib import Path
import time

import numpy as np
import torch
from transformers import AutoModel, AutoTokenizer

from semantic_experiment import join_order, metrics, normalize, score_ap, strata
from semantic_retrieval import query_features

INSTRUCTION = "Given a video search query, retrieve descriptions of videos that visually match the requested people, actions, objects and setting."


class TextEmbedder:
    def __init__(self, model_path, device):
        self.device = device
        self.tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True, padding_side="left")
        self.model = AutoModel.from_pretrained(
            model_path, local_files_only=True, dtype=torch.bfloat16,
            attn_implementation="sdpa",
        ).to(device).eval()

    @torch.inference_mode()
    def encode(self, texts, *, query=False, batch=32):
        rows = []
        for start in range(0, len(texts), batch):
            chunk = texts[start:start + batch]
            if query:
                chunk = [f"Instruct: {INSTRUCTION}\nQuery: {text}" for text in chunk]
            inputs = self.tokenizer(
                chunk, padding=True, truncation=True, max_length=512, return_tensors="pt",
            ).to(self.device)
            hidden = self.model(**inputs, use_cache=False).last_hidden_state[:, -1]
            rows.append(torch.nn.functional.normalize(hidden.float(), dim=-1).cpu().numpy())
        return np.concatenate(rows)


def score_documents(query_vectors, document_vectors, clip_indices, nclips):
    similarities = query_vectors @ document_vectors.T
    scores = np.full((len(query_vectors), nclips), -np.inf, dtype=np.float32)
    np.maximum.at(scores.T, clip_indices, similarities.T)
    return scores


def build_scores(run, output, embedder, queries, nclips):
    query_cache = output / "query-vectors.npy"
    if query_cache.exists():
        query_vectors = np.load(query_cache)
    else:
        unique = list(dict.fromkeys(queries))
        lookup = {query: index for index, query in enumerate(unique)}
        query_vectors = embedder.encode(unique, query=True)[[lookup[q] for q in queries]]
        np.save(query_cache, query_vectors)
    result = {}
    for source in ("caption-documents.json", "crop-documents-video.json"):
        path = run / "semantic-index" / source
        if not path.exists():
            continue
        docs = json.loads(path.read_text())["documents"]
        for kind in sorted({doc["kind"] for doc in docs}):
            group = [doc for doc in docs if doc["kind"] == kind]
            use_appearance = kind == "person" or "crop" in source
            texts = [(doc.get("appearance") or doc["text"]) if use_appearance else doc["text"] for doc in group]
            indices = np.asarray([doc["clip_index"] for doc in group])
            vectors = embedder.encode(texts)
            name = "qwen_" + ("crop_" if "crop" in source else "") + kind
            result[name] = score_documents(query_vectors, vectors, indices, nclips)
            np.savez_compressed(output / (name + ".npz"), vectors=vectors, clip_indices=indices)
            print(json.dumps({"completed_leg": name, "documents": len(group)}), flush=True)
    return result


def select_fusion(scores, features, relevant, dev):
    """Tune a small grid on dev, then apply the frozen weights to all rows."""
    groups = strata("person_action", features)
    candidates = []
    normed = {key: normalize(value, "z") for key, value in scores.items()}
    for code in np.unique(groups):
        subset = (groups == code) & dev
        best = None
        for basic in ("frame_max", "track_lme0.005", "track_lme0.01"):
            for video_weight in (0., .15, .3, .5, .7, .85, 1.):
                base = video_weight * normed["video"][subset] + (1 - video_weight) * normed[basic][subset]
                for leg in (None, *(name for name in scores if name.startswith("qwen_"))):
                    for semantic_weight in ((0.,) if leg is None else (.08, .18, .35, .55, .8, 1.)):
                        trial = base if leg is None else (1 - semantic_weight) * base + semantic_weight * normed[leg][subset]
                        value = float(score_ap(trial, relevant[subset]).mean())
                        if best is None or value > best["dev_ap"]:
                            best = {"group": int(code), "attribute": basic, "video_weight": video_weight,
                                    "semantic_leg": leg, "semantic_weight": semantic_weight, "dev_ap": value}
        candidates.append(best)
    fused = np.empty_like(normed["video"])
    vector = np.empty_like(fused)
    for config in candidates:
        rows = groups == config["group"]
        weight = config["video_weight"]
        base = weight * normed["video"][rows] + (1 - weight) * normed[config["attribute"]][rows]
        vector[rows] = base
        semantic_weight = config["semantic_weight"]
        leg = config["semantic_leg"]
        fused[rows] = base if leg is None else (1 - semantic_weight) * base + semantic_weight * normed[leg][rows]
    return candidates, fused, vector


def main(args):
    run, output = args.run, args.output
    output.mkdir(parents=True, exist_ok=True)
    labels = np.load(run / "offline-legs/matrices.npz")
    axis = np.load(run / "vector-photo/selected-fusion.npz")
    gallery = json.loads((run / "gallery/gallery.json").read_text())["clips"]
    gallery_ids = [clip["dataset_id"] for clip in gallery]
    queries_by_id = {row["query_id"]: row["query"] for row in json.loads((run / "queries.json").read_text())}
    queries = [queries_by_id[query_id] for query_id in labels["query_ids"]]
    features = query_features(queries)
    relevant = labels["relevant"]
    split, domains = labels["split"], labels["domains"]
    alignment = np.ix_(join_order(axis["query_ids"], labels["query_ids"]), join_order(axis["clip_ids"], labels["clip_ids"]))
    with np.load(run / "vector-photo/pool-scores.npz") as vectors:
        scores = {key: vectors[key][alignment] for key in ("video", "frame_max", "track_lme0.005", "track_lme0.01")}
    embedder = TextEmbedder(args.model, args.device)
    gallery_order = join_order(gallery_ids, labels["clip_ids"])
    scores.update({key: value[:, gallery_order] for key, value in build_scores(run, output, embedder, queries, len(gallery)).items()})
    selected, fused, vector = select_fusion(scores, features, relevant, split == "dev")
    scores.update({"fusion": fused, "fusion_without_semantic": vector})
    # Match the existing native opaque-source order when scores tie.
    aps = {key: score_ap(value, relevant) for key, value in scores.items()}
    aps["original_routed"] = labels["native_ap393"][2]
    report = {
        "selected": selected, "metrics": {name: metrics(ap, split, domains) for name, ap in aps.items()},
        "latency_measured": False, "critic": False, "reranker": False,
    }
    np.savez_compressed(output / "scores.npz", query_ids=labels["query_ids"], clip_ids=labels["clip_ids"], **scores)
    (output / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report["metrics"]["fusion"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("run", "output", "model"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--device", default="cuda:1")
    main(parser.parse_args())
