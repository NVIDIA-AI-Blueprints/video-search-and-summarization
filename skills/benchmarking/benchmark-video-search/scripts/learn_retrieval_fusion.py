# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Learn query-level retrieval weights on development queries.

The gate never observes clip identities or emits clip-level scores. Each leg
scores the full gallery independently and the gate blends them before ranking.
"""

import argparse
import json
import sqlite3
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from semantic_experiment import join_order, metrics, normalize, score_ap
from semantic_retrieval import query_features


def planner_features(plan):
    return [float(plan["person_subject"]), plan["appearance_weight"], plan["event_weight"],
            len(plan["attributes"]), len(plan["actions"]), len(plan["relations"])]


def gate_features(text_features, scores):
    normalized = np.stack([normalize(leg, "z") for leg in scores], axis=1)
    # Confidence is computed across the whole gallery. No clip ID or score
    # position is carried into the gate.
    channels = [text_features]
    for index, leg in enumerate(scores):
        relative = normalized[:, index]
        sorted_scores = np.sort(relative, axis=1)
        finite = np.isfinite(leg)
        maximum = np.max(leg, where=finite, initial=-np.inf, axis=1)
        channels.append(np.column_stack((
            np.where(np.isfinite(maximum), maximum, 0),
            sorted_scores[:, -1],
            sorted_scores[:, -1] - sorted_scores[:, -4],
            sorted_scores[:, -1] - sorted_scores[:, -20],
            finite.mean(axis=1),
        )))
        for earlier in range(index):
            channels.append((relative * normalized[:, earlier]).mean(axis=1, keepdims=True))
    return np.concatenate(channels, axis=1), normalized


def make_pairs(scores, relevant, dev_rows, seed):
    rng = np.random.default_rng(seed)
    positives, negatives = [], []
    consensus = scores.max(axis=1)
    for row in dev_rows:
        pos = np.flatnonzero(relevant[row])
        neg = np.flatnonzero(~relevant[row])
        # Rank training emphasizes difficult negatives while preserving
        # a uniform component. Query labels are used only in this loop.
        hard = neg[np.argsort(-consensus[row, neg])[:32]]
        positives.append(rng.choice(pos, 128))
        negatives.append(np.concatenate((rng.choice(hard, 96), rng.choice(neg, 32))))
    return np.asarray(positives), np.asarray(negatives)


def train(features, scores, relevant, dev, validation, *, hidden, decay, device, seed):
    torch.manual_seed(seed)
    x = torch.as_tensor(features, device=device, dtype=torch.float32)
    z = torch.as_tensor(scores, device=device, dtype=torch.float32)
    rows = np.flatnonzero(dev)
    pos, neg = make_pairs(scores, relevant, rows, seed)
    pos, neg = torch.as_tensor(pos, device=device), torch.as_tensor(neg, device=device)
    output_dim = scores.shape[1]
    gate = (nn.Linear(x.shape[1], output_dim) if not hidden else
            nn.Sequential(nn.Linear(x.shape[1], hidden), nn.GELU(), nn.Linear(hidden, output_dim))).to(device)
    optimizer = torch.optim.AdamW(gate.parameters(), lr=.006, weight_decay=decay)
    best = None
    rng = np.random.default_rng(seed)
    for epoch in range(45):
        for indices in np.array_split(rng.permutation(len(rows)), 40):
            batch_rows = rows[indices]
            weights = gate(x[batch_rows]).softmax(-1)
            leg_scores = z[batch_rows]
            views = (len(batch_rows), output_dim, -1)
            p = leg_scores.gather(2, pos[indices, None, :].expand(*views))
            n = leg_scores.gather(2, neg[indices, None, :].expand(*views))
            margin = torch.einsum("ql,qlp->qp", weights, p - n)
            loss = F.softplus(-2 * margin).mean()
            optimizer.zero_grad()
            loss.backward()
            optimizer.step()
        if epoch % 4 == 0 or epoch == 44:
            with torch.no_grad():
                weights = gate(x).softmax(-1)
                fused = torch.einsum("ql,qlg->qg", weights, z).cpu().numpy()
            value = float(score_ap(fused[validation], relevant[validation]).mean())
            if best is None or value > best[0]:
                best = (value, epoch + 1, fused, weights.cpu().numpy(),
                        {name: v.detach().cpu().clone() for name, v in gate.state_dict().items()})
    return best


def main(args):
    run = args.run
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    labels = np.load(run / "offline-legs/matrices.npz")
    ids, clips = labels["query_ids"], labels["clip_ids"]
    query_by_id = {q["query_id"]: q["query"] for q in json.loads((run / "queries.json").read_text())}
    queries = [query_by_id[qid] for qid in ids]
    dev, validation = labels["split"] == "dev", labels["split"] == "validation"
    by_leg = {}
    for source in args.input:
        with np.load(source) as data:
            axes = np.ix_(join_order(data["query_ids"], ids), join_order(data["clip_ids"], clips))
            for name in data.files:
                is_retrieval_leg = name in ("video", "frame_max", "track_lme0.01") or name.startswith("qwen_")
                if is_retrieval_leg and name not in by_leg:
                    by_leg[name] = data[name][axes]
    legs, matrices = list(by_leg), list(by_leg.values())
    if not legs:
        raise ValueError("No retrieval legs were loaded")
    text_features = query_features(queries)
    if args.planner:
        with sqlite3.connect(run / "query-plans-v2.sqlite") as db:
            plans = {query_id: planner_features(json.loads(plan)) for query_id, plan in db.execute(
                "SELECT query_id,plan FROM plans"
            )}
        text_features = np.column_stack((text_features, [plans[query_id] for query_id in ids]))
    features, scores = gate_features(text_features, matrices)
    trials, selected = [], None
    for dim in (0, 16, 48):
        original = features
        projection = {}
        if dim:
            texts = np.load(run / "qwen-semantic/query-vectors.npy")
            center = texts[dev].mean(0)
            cov = (texts[dev] - center)
            eigenvectors = np.linalg.eigh(cov.T @ cov)[1][:, -dim:]
            original = np.column_stack((features, (texts - center) @ eigenvectors))
            projection = {"text_center": center, "text_projection": eigenvectors}
        mean, std = original[dev].mean(0), original[dev].std(0).clip(1e-6)
        standardized = ((original - mean) / std).clip(-8, 8)
        for hidden in (0, 32):
            result = train(standardized, scores, labels["relevant"], dev, validation,
                           hidden=hidden, decay=.05, device=args.device, seed=19)
            summary = {"query_text_pca_dims": dim, "hidden": hidden, "epochs": result[1],
                       "validation_map": result[0]*100}
            trials.append(summary)
            print(json.dumps(summary), flush=True)
            if selected is None or result[0] > selected[0][0]:
                selected = (result, summary, {"mean": mean, "std": std, **projection})
    (_, _, fused, weights, state), config, preprocessing = selected
    aps = score_ap(fused, labels["relevant"])
    report = {"selected": config, "trials": trials, "legs": legs,
              "planner": args.planner, "atomic_crop": args.atomic_crop, "metrics": metrics(aps, labels["split"], labels["domains"]),
              "original_routed": metrics(labels["native_ap393"][2], labels["split"], labels["domains"]),
              "mean_weights": dict(zip(legs, weights.mean(0).tolist())),
              "critic": False, "reranker": False, "latency_measured": False}
    (out / "report.json").write_text(json.dumps(report, indent=2))
    np.savez_compressed(out / "retrieval.npz", query_ids=ids, clip_ids=clips, fused=fused, ap=aps, weights=weights)
    torch.save(state, out / "gate.pt")
    np.savez(out / "preprocessing.npz", **preprocessing)
    print(json.dumps(report["metrics"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("run", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--input", type=Path, nargs="+", required=True)
    parser.add_argument("--device", default="cuda:1")
    parser.add_argument("--planner", action="store_true")
    parser.add_argument("--atomic-crop", action="store_true")
    main(parser.parse_args())
