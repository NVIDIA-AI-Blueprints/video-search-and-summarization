# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Conjoin query clauses against individual people and scene/event documents."""

import argparse
import json
from pathlib import Path
import sqlite3

import numpy as np

from qwen_semantic_fusion import TextEmbedder


APPEARANCE = "qwen_atomic_appearance"
EVENT = "qwen_atomic_event"


def phrases(plan):
    return list(dict.fromkeys(
        plan["attributes"] + plan["actions"] + plan["relations"]
    ))


class AtomicSemanticIndex:
    def __init__(self, run, nclips, *, crop):
        self.nclips = nclips
        locations = {
            "appearance": run / "qwen-semantic/qwen_person.npz",
            "action": run / "qwen-semantic/qwen_event.npz",
            "relation": run / "qwen-semantic/qwen_scene.npz",
        }
        self.indexes = {}
        for kind, path in locations.items():
            with np.load(path) as doc:
                self.indexes[kind] = (doc["clip_indices"], doc["vectors"])
        if crop:
            with np.load(run / "qwen-semantic-crops/qwen_crop_crop.npz") as doc:
                indices, vectors = self.indexes["appearance"]
                self.indexes["appearance"] = (
                    np.concatenate((indices, doc["clip_indices"])),
                    np.concatenate((vectors, doc["vectors"])),
                )

    def atom_matrix(self, vectors, kind):
        documents = self.indexes[kind][1]
        raw = vectors @ documents.T
        # Use the same threshold scale for each requested phrase, even when
        # different concepts occupy very different cosine ranges.
        return (raw - raw.mean(1, keepdims=True)) / raw.std(1, keepdims=True).clip(1e-6)

    def pool(self, document_scores, kind):
        scores = np.full(self.nclips, -5., dtype=np.float32)
        np.maximum.at(scores, self.indexes[kind][0], document_scores)
        return scores

    def score(self, plan, table):
        appearance = plan["attributes"]
        if appearance:
            matrix = np.stack([table["appearance"][phrase] for phrase in appearance])
            # Intersect evidence inside the same person document, before
            # comparing different people or clips.
            same_person = .5 * matrix.min(0) + .5 * matrix.mean(0)
            scores = {APPEARANCE: self.pool(same_person, "appearance")}
        else:
            scores = {APPEARANCE: np.zeros(self.nclips, dtype=np.float32)}
        components = []
        for key, kind in (("actions", "action"), ("relations", "relation")):
            if plan[key]:
                matrix = np.stack([table[kind][phrase] for phrase in plan[key]])
                components.append(self.pool(.5 * matrix.min(0) + .5 * matrix.mean(0), kind))
        scores[EVENT] = np.mean(components, axis=0) if components else np.zeros(self.nclips, dtype=np.float32)
        return scores

    def fresh_score(self, plan, embedder):
        requested = phrases(plan)
        if not requested:
            return self.score(plan, {})
        vectors = embedder.encode(requested, query=True)
        table = {kind: dict(zip(requested, self.atom_matrix(vectors, kind)))
                 for kind in self.indexes}
        return self.score(plan, table)


def main(args):
    run = args.run
    labels = np.load(run / "offline-legs/matrices.npz")
    gallery = json.loads((run / "gallery/gallery.json").read_text())["clips"]
    index = AtomicSemanticIndex(run, len(gallery), crop=args.crop)
    with sqlite3.connect(run / "query-plans-v2.sqlite") as db:
        plans_by_id = {query_id: json.loads(plan) for query_id, plan in db.execute("SELECT query_id,plan FROM plans")}
    plans = [plans_by_id[query_id] for query_id in labels["query_ids"]]
    requested = sorted({phrase for plan in plans for phrase in phrases(plan)})
    embedder = TextEmbedder(run / "models/qwen3-embedding-0.6b", args.device)
    vectors = embedder.encode(requested, query=True)
    table = {kind: dict(zip(requested, index.atom_matrix(vectors, kind))) for kind in index.indexes}
    results = [index.score(plan, table) for plan in plans]
    # This artifact uses gallery order and the evaluation runner aligns it
    # before fitting the gate. Labels are never inputs to index scoring.
    np.savez_compressed(args.out, query_ids=labels["query_ids"],
                        clip_ids=np.asarray([clip["dataset_id"] for clip in gallery]),
                        **{key: np.stack([item[key] for item in results]) for key in (APPEARANCE, EVENT)})
    print(json.dumps({"query_count": len(plans), "unique_query_phrases": len(requested),
                      "crop": args.crop, "out": str(args.out)}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--device", default="cuda:1")
    parser.add_argument("--crop", action="store_true")
    main(parser.parse_args())
