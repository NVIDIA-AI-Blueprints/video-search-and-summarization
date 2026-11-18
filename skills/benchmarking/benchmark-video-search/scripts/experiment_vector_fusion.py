# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Dev-selected exact-vector fusion sweep; labels are isolated to evaluation."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import re
import sqlite3
import time
import numpy as np
from fusion_vector_engine import FusionVectorEngine


APPEARANCE = re.compile(r"\b(black|white|red|green|blue|yellow|orange|pink|purple|brown|gray|grey|beige|maroon|navy|teal|coat|jacket|shirt|shorts|trousers|pants|jeans|leggings|skirt|dress|sweater|sweatshirt|hoodie|hooded|backpack|handbag|boots|shoes|sneakers|sandals|helmet|hat|cap|glasses|scarf|hair|bald|sleeve|sleeves|striped|plaid|checkered|wearing|clothed)\b", re.I)
ACTION = re.compile(r"\b(fall|falling|fallen|fight|fighting|run|running|walk|walking|jump|jumping|climb|climbing|carry|carrying|throw|throwing|chase|chasing|sit|sitting|stand|standing|ride|riding|drive|driving|smoke|smoking|steal|stealing|hit|hitting|collision|crash|push|pushing|pull|pulling|enter|entering|leave|leaving|lift|lifting|warehouse|traffic|car|vehicle|truck|forklift|indoors|outdoors)\b", re.I)
TIE_ORDER = None


def ap(scores, relevant):
    # Dataset filenames never decide a residual score tie.
    tie_order = np.arange(scores.shape[1]) if TIE_ORDER is None else TIE_ORDER
    order = tie_order[np.argsort(-scores[:, tie_order], axis=1, stable=True)]
    hit = np.take_along_axis(relevant, order, axis=1)
    included = np.take_along_axis(np.isfinite(scores), order, axis=1)
    hit &= included
    return ((np.cumsum(hit, axis=1) * hit) / np.arange(1, scores.shape[1] + 1)).sum(axis=1) / relevant.sum(axis=1)


def normalise(x, kind):
    x = x.copy()
    floor = np.nanmin(np.where(np.isfinite(x), x, np.nan), axis=1, keepdims=True)
    x = np.where(np.isfinite(x), x, floor - 0.02)
    if kind == "z":
        return (x - x.mean(axis=1, keepdims=True)) / x.std(axis=1, keepdims=True).clip(1e-6)
    if kind == "minmax":
        return (x - x.min(axis=1, keepdims=True)) / np.ptp(x, axis=1, keepdims=True).clip(1e-6)
    raise ValueError(kind)


def main(args):
    global TIE_ORDER
    args.output.mkdir(exist_ok=True, parents=True)
    manifest = json.loads((args.gallery / "gallery.json").read_text())
    TIE_ORDER = np.argsort([x["sensor_id"] for x in manifest["clips"]], stable=True)
    q = json.loads(args.queries.read_text())
    labels = np.load(args.matrices)
    query_index = {x: i for i, x in enumerate(labels["query_ids"])}
    clip_index = {x: i for i, x in enumerate(labels["clip_ids"])}
    qi = [query_index[x["query_id"]] for x in q]
    ci = [clip_index[x["dataset_id"]] for x in manifest["clips"]]
    rel = labels["relevant"][qi][:, ci]
    split, domains = labels["split"][qi], labels["domains"][qi]
    if args.reuse:
        cache = np.load(args.output / "pool-scores.npz")
        scores = {k: cache[k] for k in cache.files}
    else:
        db = sqlite3.connect(args.embeddings)
        lookup = {(leg, text): np.frombuffer(vector, dtype=np.float32) for leg, text, vector in db.execute("select leg,text,vector from embeddings")}
        if args.photo_embeddings:
            other = sqlite3.connect(args.photo_embeddings)
            lookup.update({(leg, text): np.frombuffer(vector, dtype=np.float32) for leg, text, vector in other.execute("select leg,text,vector from embeddings")})
        missing = [(leg, item["query_id"]) for item in q for leg in (args.cv_leg, "video") if (leg, item["query"]) not in lookup]
        if missing:
            raise ValueError(f"Incomplete embeddings: {len(missing)}")
        cv = np.stack([lookup[args.cv_leg, x["query"]] for x in q])
        video = np.stack([lookup["video", x["query"]] for x in q])
        engine = FusionVectorEngine(args.gallery)
        score_parts = {}
        started = time.perf_counter()
        for start in range(0, len(q), 32):
            batch = engine.score(cv[start:start + 32], video[start:start + 32])
            for name, value in batch.items():
                score_parts.setdefault(name, []).append(value)
            if start % 320 == 0:
                print(json.dumps({"scored": min(start + 32, len(q)), "wall_s": time.perf_counter() - started}), flush=True)
        scores = {k: np.concatenate(v) for k, v in score_parts.items()}
        if args.plans:
            plans = sqlite3.connect(args.plans)
            plan_lookup = {qid: json.loads(plan) for qid, plan in plans.execute("select query_id,plan from plans")}
            phrase_lookup = {text: np.frombuffer(vector, np.float32) for text, vector in plans.execute("select text,vector from phrases")}
            atomic = {name: scores["frame_max"].copy() for name in ("attribute_mean", "attribute_min", "attribute_logprob", "attribute_clip_or_control")}
            weights = []
            for i, query in enumerate(q):
                plan = plan_lookup[query["query_id"]]
                phrases = plan["attributes"]
                aw, ew = plan["appearance_weight"], plan["event_weight"]
                weights.append(ew / max(aw + ew, 1e-6))
                if phrases:
                    out = engine.score_attributes(np.stack([phrase_lookup[p] for p in phrases]))
                    for name, value in out.items():
                        atomic[name][i] = value
                if i % 500 == 0:
                    print(json.dumps({"atomic_scored": i}), flush=True)
            scores.update(atomic)
            np.save(args.output / "planner-video-weights.npy", np.asarray(weights, np.float32))
        np.savez(args.output / "pool-scores.npz", **scores)
    dev = split == "dev"
    trials = []
    aps = {name: ap(x, rel) for name, x in scores.items()}
    for name, values in aps.items():
        trials.append({"name": name, "type": "single", "dev": float(values[dev].mean())})
    appearance = np.array([bool(APPEARANCE.search(x["query"])) for x in q])
    action = np.array([bool(ACTION.search(x["query"])) for x in q])
    video = scores["video"]
    # All tuning happens on dev. No domain label or relevant-clip metadata is
    # available to the scoring engine or the query-only fusion heuristics.
    for leg, attr in scores.items():
        if leg == "video":
            continue
        for norm in ("z", "minmax"):
            a, v = normalise(attr, norm), normalise(video, norm)
            for weight in (0., 0.1, 0.25, 0.5, 0.75, 0.9, 1.):
                values = ap((1 - weight) * a[dev] + weight * v[dev], rel[dev])
                trials.append({"name": f"{leg}+video", "type": "fixed", "leg": leg, "norm": norm, "weight": weight, "dev": float(values.mean())})
            for appear_weight, mixed_weight, event_weight in ((0., .25, 1.), (.05, .5, .95), (.1, .5, .9), (.1, .75, 1.)):
                weight = np.where(appearance, np.where(action, mixed_weight, appear_weight), event_weight)
                values = ap((1 - weight[dev, None]) * a[dev] + weight[dev, None] * v[dev], rel[dev])
                trials.append({"name": f"{leg}+video-query-soft", "type": "query-soft", "leg": leg, "norm": norm, "weights": [appear_weight, mixed_weight, event_weight], "dev": float(values.mean())})
            if args.plans:
                for offset in (-.2, 0., .2):
                    weight = (np.load(args.output / "planner-video-weights.npy") + offset).clip(0, 1)
                    values = ap((1 - weight[dev, None]) * a[dev] + weight[dev, None] * v[dev], rel[dev])
                    trials.append({"name": f"{leg}+video-agentic", "type": "agentic", "leg": leg, "norm": norm, "offset": offset, "dev": float(values.mean())})
    trials.sort(key=lambda x: -x["dev"])
    selected = trials[0]
    if selected["type"] == "single":
        fused = scores[selected["name"]]
    else:
        weight = selected.get("weight")
        if selected["type"] == "query-soft":
            wa, wm, we = selected["weights"]
            weight = np.where(appearance, np.where(action, wm, wa), we)[:, None]
        elif selected["type"] == "agentic":
            weight = (np.load(args.output / "planner-video-weights.npy") + selected["offset"]).clip(0, 1)[:, None]
        fused = (1 - weight) * normalise(scores[selected["leg"]], selected["norm"]) + weight * normalise(video, selected["norm"])
    aps["dev_selected_fusion"] = ap(fused, rel)
    # Controlled same-generation replay of the previous QUERY-derived route.
    # Native embed similarities in saved JSON are rounded to 2 decimals.
    # Use native AP (rescored from preserved ordered IDs), never rerank those
    # rounded values to construct the baseline.
    aps["same_generation_routed"] = np.where(labels["effective_routes"][2, qi] == "embed", labels["native_ap393"][0, qi], labels["native_ap393"][1, qi])
    aps["original_generation_routed"] = labels["native_ap393"][2, qi]
    aps["current_vector_routed"] = ap(np.where((labels["effective_routes"][2, qi] == "embed")[:, None], scores["video"], scores["frame_max"]), rel)
    if args.plans:
        weights = np.load(args.output / "planner-video-weights.npy")
        aps["planner_hard_routed"] = ap(np.where((weights >= .5)[:, None], scores["video"], scores["frame_max"]), rel)
    report = {"selection": selected, "dev_trials": trials, "metrics": {}, "latency_measured": False, "protocol": "Grouped split from offline-legs; select on dev only. Same-generation routed uses prior query-derived choices; labels evaluation-only."}
    for name, values in aps.items():
        report["metrics"][name] = {}
        for part in ("dev", "validation", "test", "all"):
            mask = np.ones(len(q), bool) if part == "all" else split == part
            report["metrics"][name][part] = {d: float(values[mask & ((domains == d) if d != "overall" else True)].mean() * 100) for d in ("pas", "event", "overall")}
    np.savez(args.output / "selected-fusion.npz", scores=fused, query_ids=np.array([x["query_id"] for x in q]), clip_ids=np.array([x["dataset_id"] for x in manifest["clips"]]), ap=aps["dev_selected_fusion"])
    (args.output / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps({"selected": selected, "metrics": report["metrics"]["dev_selected_fusion"], "same_generation": report["metrics"]["same_generation_routed"]}), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for arg in ("gallery", "queries", "matrices", "embeddings", "output"):
        p.add_argument("--" + arg, type=Path, required=True)
    p.add_argument("--reuse", action="store_true")
    p.add_argument("--cv-leg", default="cv")
    p.add_argument("--photo-embeddings", type=Path)
    p.add_argument("--plans", type=Path)
    main(p.parse_args())
