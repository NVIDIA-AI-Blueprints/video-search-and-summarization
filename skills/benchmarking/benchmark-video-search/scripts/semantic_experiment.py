# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Replay full-gallery caption and exact vector retrieval with dev-only selection."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import time

import numpy as np

from semantic_index import CROP_INDEX, DIMENSION, read_only, write_json
from semantic_retrieval import SemanticRetriever, query_features


NORMALIZATIONS = ("z", "minmax")
BASE_WEIGHTS = (0., .1, .25, .4, .5, .6, .75, .9, 1.)
CAPTION_WEIGHTS = (.05, .1, .2, .35, .5, .7, 1.)
PARTS = ("dev", "validation", "test", "all")
CROP_BENCHMARK_COUNT = 1590
VECTOR_LEGS = {"video", "frame_max", "parent_vector"}
QUERY_GROUPS = {
    "fixed": ("All queries",),
    "appearance": ("No recognized appearance phrase", "Recognized appearance phrase"),
    "specificity": ("No recognized appearance phrase", "Appearance with up to two other terms",
                    "Appearance with more than two other terms"),
    "person_action": ("Other queries without appearance", "Appearance with up to two other terms",
                      "Appearance with more than two other terms", "Short action and little extra context"),
}


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def join_order(source_ids, target_ids):
    lookup = {key: index for index, key in enumerate(source_ids)}
    if len(lookup) != len(source_ids) or set(lookup) != set(target_ids) or len(target_ids) != len(source_ids):
        raise ValueError("Query or clip IDs are duplicated, missing, or extra")
    return np.array([lookup[key] for key in target_ids], dtype=np.intp)


def score_ap(scores, relevant):
    order = np.argsort(-scores, axis=1, kind="stable")
    hits = np.take_along_axis(relevant, order, axis=1)
    positions = np.arange(1, hits.shape[1] + 1)
    return (np.cumsum(hits, axis=1) * hits / positions).sum(axis=1) / relevant.sum(axis=1)


def normalize(scores, method):
    valid = np.isfinite(scores)
    row_floor = np.min(scores, axis=1, where=valid, initial=np.inf, keepdims=True)
    floor = np.where(np.isfinite(row_floor), row_floor - .02, 0.)
    value = np.where(valid, scores, floor)
    if method == "z":
        return (value - value.mean(axis=1, keepdims=True)) / value.std(axis=1, keepdims=True).clip(1e-6)
    if method == "minmax":
        return (value - value.min(axis=1, keepdims=True)) / np.ptp(value, axis=1, keepdims=True).clip(1e-6)
    raise ValueError(method)


def caption_profiles(channels):
    profiles = dict(channels)
    for group in ("scene", "event"):
        profiles[f"hybrid_{group}"] = (channels[f"dense_{group}"] + channels[f"bm25_{group}"]) * .5
    profiles["dense_context"] = (.35 * channels["dense_scene"] + .65 * channels["dense_event"])
    profiles["bm25_context"] = (.35 * channels["bm25_scene"] + .65 * channels["bm25_event"])
    profiles["hybrid_context"] = (.35 * profiles["hybrid_scene"] + .65 * profiles["hybrid_event"])
    if "hybrid_person" in profiles:
        profiles["hybrid_context_person"] = (.75 * profiles["hybrid_context"] +
                                             .25 * profiles["hybrid_person"])
    return profiles


def strata(name, features):
    appearance, length, residual, action = features.T
    if name == "fixed":
        return np.zeros(len(features), dtype=np.int8)
    if name == "appearance":
        return appearance
    if name == "specificity":
        return np.where(appearance == 0, 0, np.where(residual <= 2, 1, 2))
    if name == "person_action":
        return np.where((appearance == 0) & (action == 1) & (length <= 5) & (residual <= 1),
                        3, strata("specificity", features))
    raise ValueError(name)


def blend(video, frames, captions, config):
    video_weight = config["video_weight"]
    caption_weight = config["caption_weight"]
    if caption_weight == 1:
        return captions[config["caption"]]
    score = (video_weight * video + (1 - video_weight) * frames)
    if caption_weight:
        score = (1 - caption_weight) * score + caption_weight * captions[config["caption"]]
    return score


def candidate(video_weight, caption_weight=0., caption=None):
    return {"video_weight": float(video_weight), "caption_weight": float(caption_weight), "caption": caption}


def trial_candidates(family, names):
    if family == "caption_only":
        for name in names:
            yield candidate(0, 1, name)
    elif family == "video_frames":
        for weight in BASE_WEIGHTS:
            yield candidate(weight)
    elif family == "parent_vector_only":
        yield candidate(1)
    else:
        weights = {
            "caption_video": (1.,),
            "caption_frames": (0.,),
            "caption_video_frames": (0., .25, .5, .75, 1.),
            "caption_parent_vector": (1.,),
        }[family]
        for video_weight in weights:
            for name in names:
                for caption_weight in CAPTION_WEIGHTS:
                    if caption_weight < 1:
                        yield candidate(video_weight, caption_weight, name)


def select(dev_scores, dev_features, dev_relevance):
    """Compute AP only on the supplied development rows."""
    families = ["caption_only", "video_frames", "caption_video", "caption_frames", "caption_video_frames"]
    if "parent_vector" in dev_scores:
        families.extend(("parent_vector_only", "caption_parent_vector"))
    trials, finalists = [], {family: [] for family in families}
    for norm in NORMALIZATIONS:
        caption = {k: normalize(v, norm) for k, v in dev_scores.items()
                   if k not in VECTOR_LEGS}
        profiles = caption_profiles(caption)
        vectors = {key: normalize(dev_scores[key], norm) for key in VECTOR_LEGS & dev_scores.keys()}
        frames = vectors["frame_max"]
        memberships = {route: strata(route, dev_features) for route in QUERY_GROUPS}
        subsets = {
            (route, int(code)): np.flatnonzero(groups == code)
            for route, groups in memberships.items() for code in np.unique(groups)
        }
        for family in families:
            branch_scores = {key: [] for key in subsets}
            configs = list(trial_candidates(family, profiles.keys()))
            vector_leg = "parent_vector" if "parent_vector" in family else "video"
            for index, config in enumerate(configs):
                scores = blend(vectors[vector_leg], frames, profiles, config)
                values = score_ap(scores, dev_relevance)
                for key, rows in subsets.items():
                    branch_scores[key].append(float(values[rows].mean()))
                trials.append({
                    "family": family, "normalization": norm, **config,
                    "dev": {f"{route}:{code}": branch_scores[(route, code)][index]
                            for route, code in subsets},
                })
            for route, membership in memberships.items():
                branches = {}
                dev_total = 0.
                for code in np.unique(membership):
                    key = (route, int(code))
                    best_index = int(np.argmax(branch_scores[key]))
                    branches[str(code)] = configs[best_index]
                    dev_total += branch_scores[key][best_index] * len(subsets[key])
                finalists[family].append({
                    "normalization": norm, "route": route, "vector_leg": vector_leg, "branches": branches,
                    "dev": dev_total / len(dev_relevance),
                })
        print(json.dumps({"dev_normalization_finished": norm, "trials": len(trials)}), flush=True)
    return {key: max(rows, key=lambda entry: entry["dev"]) for key, rows in finalists.items()}, trials, finalists


def apply_selection(scores, features, config):
    """Apply a frozen configuration using scores and query text features alone."""
    norm = config["normalization"]
    caption = {key: normalize(value, norm) for key, value in scores.items()
               if key not in VECTOR_LEGS}
    profiles = caption_profiles(caption)
    result = np.empty_like(scores["video"])
    groups = strata(config["route"], features)
    for code in np.unique(groups):
        rows = groups == code
        result[rows] = blend(
            normalize(scores[config["vector_leg"]][rows], norm),
            normalize(scores["frame_max"][rows], norm),
            {name: value[rows] for name, value in profiles.items()}, config["branches"][str(code)],
        )
    return result


def ordered_query_vectors(path, queries):
    with closing(read_only(path)) as db:
        vectors = {text: np.frombuffer(vector, dtype="<f4") for text, vector in db.execute(
            "SELECT text,vector FROM embeddings WHERE leg='video'"
        )}
    missing = {row["query"] for row in queries if row["query"] not in vectors}
    if missing:
        raise ValueError(f"Missing {len(missing)} unique original Cosmos query embeddings")
    result = np.stack([vectors[row["query"]] for row in queries])
    if result.shape != (len(queries), DIMENSION):
        raise ValueError("Cosmos query embedding shape mismatch")
    return result


def load_vector_scores(run, query_ids, clip_ids):
    pool = run / "vector-plain" / "pool-scores.npz"
    ordering = pool.with_name("selected-fusion.npz")
    with np.load(ordering) as axis, np.load(pool) as raw:
        row_order = join_order(axis["query_ids"], query_ids)
        col_order = join_order(axis["clip_ids"], clip_ids)
        order = np.ix_(row_order, col_order)
        result = {leg: raw[leg][order] for leg in ("video", "frame_max")}
        result["parent_vector"] = axis["scores"][order]
    for leg, value in result.items():
        if value.shape != (len(query_ids), len(clip_ids)) or not np.isfinite(value).any(axis=1).all():
            raise ValueError(f"Incomplete vector scores for {leg}")
    return result, {str(path.relative_to(run)): hash_file(path) for path in (pool, ordering)}


def metrics(values, split, domains):
    return {
        part: {
            domain: float(values[((split == part) if part != "all" else np.ones(len(split), bool)) &
                                 ((domains == domain) if domain != "overall" else np.ones(len(split), bool))]
                          .mean() * 100)
            for domain in ("overall", "pas", "event")
        }
        for part in PARTS
    }


def effects(fused, baseline, split):
    result = {}
    for part in PARTS:
        delta = (fused - baseline) if part == "all" else (fused - baseline)[split == part]
        result[part] = {
            "mean_delta_points": float(delta.mean() * 100), "improved": int((delta > 1e-9).sum()),
            "degraded": int((delta < -1e-9).sum()), "tied": int((np.abs(delta) <= 1e-9).sum()),
        }
    return result


def save_scores(path, **columns):
    staging = path.with_suffix(".tmp.npz")
    np.savez_compressed(staging, **columns)
    staging.replace(path)


def render(report):
    metrics_ = report["metrics_pct"]
    headline = metrics_["dev_selected_fusion"]
    select_ = report["chosen"]["dev_selected_fusion"]
    refs = report["coverage"]
    corpus = (
        f'{refs["caption_rows"]}/{refs["expected_clips"]} caption responses, '
        f'{refs["clips_with_documents"]} clips indexed, '
        f'{refs["unique_embedding_chunks"]} distinct embedded text chunks, '
        f'{refs["clips_with_person_appearance"]} clips with person appearance evidence'
    )
    if report.get("crop_coverage"):
        crop = report["crop_coverage"]
        corpus += (f'. Video contact-sheet coverage was {crop["annotation_rows"]}/{crop["expected_annotations"]} observations '
                   f'and {crop["clips_with_documents"]} clips')
    method_names = {
        "video": "Exact whole-video", "frame_max": "Frame max", "caption_only": "Dev-selected captions",
        "video_frames": "Dev-selected video + frames", "caption_video": "Captions + exact whole-video",
        "caption_frames": "Captions + frame max", "caption_video_frames": "Captions + video + frames",
        "parent_vector_only": "Parent dev-selected vector fusion",
        "caption_parent_vector": "Captions + parent vector fusion",
        "dev_selected_fusion": "Best overall configuration by dev", "history_routed": "Historical routed",
    }
    lines = [
        "# Full-gallery semantic retrieval experiment", "",
        f'The dev-selected configuration reached **{headline["all"]["overall"]:.2f}% mAP@393** '
        f'across 6,040 queries and **{headline["test"]["overall"]:.2f}%** on the internal test split. '
        f'It was {80 - headline["all"]["overall"]:.2f} percentage points below the 80% overall target.',
        f'On internal test, it scored {headline["test"]["pas"]:.2f}% for person appearance search and '
        f'{headline["test"]["event"]:.2f}% for event queries.',
        "",
        f'Caption coverage was {corpus}. Parse counts were {refs["parsed_rows"]}. '
        f'Document counts were {refs["documents_by_kind"]}.',
        "",
        'Query-independent visual captions supplied scene and event documents and separate person records. '
        'Cosmos text-to-text similarity, BM25, and same-person appearance conjunction score the full gallery. '
        'The encoder scores long descriptions in bounded chunks. The lexical index retains the full descriptions. '
        'The fusion uses query text to choose among fixed weights learned on dev. '
        'The replay uses zero query-time VLM calls, critics, or rerankers.',
        "",
        'The frozen grouped split has 3,574 dev, 1,282 validation, and 1,184 test queries. '
        'Historical reports have already exposed aggregate benchmark results, so validation and test '
        'are internal holdouts for this sweep. The all-query column includes dev.',
        "",
        '| Method | Dev | Validation | Test | All |',
        '|---|---:|---:|---:|---:|',
    ]
    for key, label in method_names.items():
        values = metrics_[key]
        cells = [f'{values[part]["overall"]:.2f}' for part in PARTS]
        lines.append(f'| {label} | {" | ".join(cells)} |')
    lines += [
        "",
        "## Caption complementarity", "",
        "| Reference | With captions | All Δ | Test Δ | All improved / degraded / tied |",
        "|---|---|---:|---:|---:|",
    ]
    for key, values in report["caption_complementarity"].items():
        fused, reference = key.split("-minus-")
        overall = values["all"]
        lines.append(
            f'| {method_names[reference]} | {method_names[fused]} | {overall["mean_delta_points"]:+.2f} '
            f'| {values["test"]["mean_delta_points"]:+.2f} | {overall["improved"]:,} / '
            f'{overall["degraded"]:,} / {overall["tied"]:,} |'
        )
    lines += [
        "",
        "## Chosen configuration", "",
        f'{report["chosen_family"]} with {select_["normalization"]} normalization and '
        f'{select_["route"]} query grouping. The sweep evaluated {report["dev_trials"]:,} scoring '
        'configurations on dev. Within each query group, selection uses mean AP on that group’s dev rows.',
        "",
        "| Query text group | Vector weight | Frame weight | Caption weight | Caption scores |",
        "|---|---:|---:|---:|---|",
    ]
    for code, branch in select_["branches"].items():
        caption_weight = branch["caption_weight"]
        vector_weight = (1 - caption_weight) * branch["video_weight"]
        frame_weight = (1 - caption_weight) * (1 - branch["video_weight"])
        lines.append(
            f'| {QUERY_GROUPS[select_["route"]][int(code)]} | {vector_weight:.3f} | {frame_weight:.3f} '
            f'| {caption_weight:.3f} | {branch["caption"] or "—"} |'
        )
    lines += [
        "",
        f'The vector column uses {select_["vector_leg"]}. The JSON artifacts record every dev trial.',
        "",
        'Retrieval evaluation joins query IDs and clip IDs explicitly to the label matrix and vector scores. '
        'The whole-video, frame, and parent-selected vector scores come from the exact replay. Historical AP '
        'comes from preserved native rankings. Caption source hashes and the embedding model are recorded in '
        'the index manifest.',
        "",
        '**Mean end-to-end query latency is unmeasured.** This was an offline replay of original query '
        'embeddings and exact parent vector scores. Caption embeddings were generated at ingestion.',
        "",
    ]
    return "\n".join(lines)


def main(run, include_crops):
    base = run / "semantic-index"
    out = base / "with-crops" if include_crops else base
    gallery_file = run / "gallery" / "gallery.json"
    queries_file = run / "queries.json"
    labels_file = run / "offline-legs" / "matrices.npz"
    caption_file = base / "caption-index.json"
    manifest = json.loads(caption_file.read_text())
    crop_file = base / CROP_INDEX
    crops = json.loads(crop_file.read_text()) if include_crops else None
    if crops is not None and (
        crops["expected_annotations"] != CROP_BENCHMARK_COUNT or crops["annotation_rows"] != CROP_BENCHMARK_COUNT
    ):
        raise ValueError(f"Full crop benchmark requires all {CROP_BENCHMARK_COUNT:,} video annotations")
    clip_ids = np.array([clip["dataset_id"] for clip in json.loads(gallery_file.read_text())["clips"]])
    if manifest["gallery_sha256"] != hash_file(gallery_file):
        raise ValueError("Caption index gallery order differs from gallery manifest")
    if manifest["caption_rows"] != manifest["expected_clips"] or len(clip_ids) != 393:
        raise ValueError("Full-gallery experiment requires all 393 caption rows")
    queries = json.loads(queries_file.read_text())
    query_ids = np.array([row["query_id"] for row in queries])
    texts = [row["query"] for row in queries]
    if len(queries) != 6040:
        raise ValueError("Full-gallery experiment requires all 6,040 queries")
    features = query_features(texts)
    vectors = ordered_query_vectors(run / "query-embeddings.sqlite", queries)
    vector_scores, provenance = load_vector_scores(run, query_ids, clip_ids)
    retriever = SemanticRetriever(base, include_crops=include_crops)
    out.mkdir(exist_ok=True)
    chunks = {}
    started = time.perf_counter()
    for start in range(0, len(texts), 256):
        for key, value in retriever.score(texts[start:start + 256], vectors[start:start + 256]).items():
            chunks.setdefault(key, []).append(value)
    scores = {key: np.concatenate(values) for key, values in chunks.items()}
    del chunks
    print(json.dumps({"caption_queries_scored": len(texts), "offline_scoring_wall_seconds": time.perf_counter() - started}),
          flush=True)
    save_scores(out / "semantic-scores.npz", query_ids=query_ids, clip_ids=clip_ids, **scores)
    scores.update(vector_scores)
    with np.load(labels_file) as labels:
        qi = join_order(labels["query_ids"], query_ids)
        ci = join_order(labels["clip_ids"], clip_ids)
        relevance = labels["relevant"][np.ix_(qi, ci)].astype(bool, copy=False)
        split, domains = labels["split"][qi], labels["domains"][qi]
        historical = labels["native_ap393"][2, qi]
    counts = {part: int((split == part).sum()) for part in PARTS if part != "all"}
    if counts != {"dev": 3574, "validation": 1282, "test": 1184} or (relevance.sum(axis=1) == 0).any():
        raise ValueError("Frozen grouped split counts or relevance are invalid")
    dev = split == "dev"
    chosen, trials, finalists = select({key: value[dev] for key, value in scores.items()}, features[dev], relevance[dev])
    best_family = max(chosen, key=lambda family: chosen[family]["dev"])
    chosen["dev_selected_fusion"] = chosen[best_family]
    write_json(out / "dev-trials.json", {"trials": trials, "family_finalists": finalists, "selected": chosen})
    fused = {name: apply_selection(scores, features, config) for name, config in chosen.items()}
    aps = {name: score_ap(value, relevance) for name, value in {**scores, **fused}.items()}
    aps["history_routed"] = historical
    for key, config in chosen.items():
        if not np.isclose(aps[key][dev].mean(), config["dev"], atol=1e-6, rtol=0):
            raise ValueError(f"Frozen configuration did not reproduce dev selection for {key}")
    save_scores(out / "fusion-scores.npz", query_ids=query_ids, clip_ids=clip_ids,
                **vector_scores, **fused)
    save_scores(out / "query-ap.npz", query_ids=query_ids, **aps)
    for path in (gallery_file, queries_file, labels_file, caption_file):
        provenance[str(path.relative_to(run))] = hash_file(path)
    if crops:
        provenance[str(crop_file.relative_to(run))] = hash_file(crop_file)
    provenance["original_cosmos_query_vectors_ordered_f32"] = hashlib.sha256(vectors.tobytes()).hexdigest()
    report = {
        "query_count": len(queries), "gallery_count": len(clip_ids), "split_counts": counts,
        "coverage": {key: value for key, value in manifest.items() if key not in {"documents", "sources"}},
        "crop_coverage": {key: value for key, value in crops.items() if key not in {"documents", "sources"}}
        if crops else None,
        "chosen_family": best_family, "chosen": chosen, "dev_trials": len(trials),
        "metrics_pct": {name: metrics(values, split, domains) for name, values in aps.items()},
        "caption_complementarity": {
            f"{new}-minus-{ref}": effects(aps[new], aps[ref], split)
            for new, ref in (("caption_video", "video"), ("caption_frames", "frame_max"),
                             ("caption_video_frames", "video_frames"),
                             ("caption_parent_vector", "parent_vector_only"))
        },
        "provenance_sha256": provenance, "critic": False, "reranker": False,
        "latency": {"e2e_measured": False},
    }
    write_json(out / "report.json", report)
    (out / "report.md").write_text(render(report))
    print(json.dumps({"chosen_family": best_family, "chosen": chosen["dev_selected_fusion"],
                      "metrics_pct": report["metrics_pct"]["dev_selected_fusion"]}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--crops", action="store_true", help="Require all 1,590 video contact-sheet annotations")
    args = parser.parse_args()
    main(args.run, args.crops)
