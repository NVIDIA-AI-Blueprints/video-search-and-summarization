# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run the frozen fusion stack with fresh queries, recording latency and AP."""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
from time import perf_counter

import httpx
import numpy as np
import torch
from torch import nn

from atomic_semantic_fusion import AtomicSemanticIndex
from attribute_color_leg import ColorIndex
from collect_fusion_plans import SYSTEM, parse_plan
from fusion_vector_engine import FusionVectorEngine
from learn_retrieval_fusion import gate_features, planner_features
from qwen_semantic_fusion import TextEmbedder, score_documents
from qwen_visual_fusion import VisualEmbedder
from semantic_retrieval import query_features


class FusionSearch:
    def __init__(self, run, gate_dir, device, endpoint):
        self.endpoint = endpoint.rstrip("/")
        report = json.loads((gate_dir / "report.json").read_text())
        self.legs = report["legs"]
        self.planner = report.get("planner", False)
        self.engine = FusionVectorEngine(run / "gallery", device=device)
        self.gallery = self.engine.manifest["clips"]
        self.text = None
        self.visual = {}
        self.documents = {}
        self.color = None
        if "color_regions" in self.legs:
            with np.load(run / "color-region-index.npz") as colors:
                self.color = ColorIndex(colors["values"], colors["clips"], len(self.gallery))
        self.atomic = None
        if any(leg.startswith("qwen_atomic_") for leg in self.legs):
            if not self.planner:
                raise ValueError("Atomic semantic scores require a query planner")
            self.atomic = AtomicSemanticIndex(run, len(self.gallery), crop=report.get("atomic_crop", False))
        for leg in self.legs:
            if leg.startswith("qwen_atomic_"):
                continue
            if leg.startswith("qwen_visual_"):
                kind = leg.removeprefix("qwen_visual_")
                size = "8b" if kind.startswith("8b_") else "2b"
                if size not in self.visual:
                    self.visual[size] = VisualEmbedder(run / "models" / ("qwen3-vl-embedding-" + size), device)
                if kind.startswith("mixed_"):
                    index_dir = "qwen-visual-mixed-2b"
                    kind = kind.removeprefix("mixed_")
                else:
                    index_dir = "qwen-visual-8b" if size == "8b" else "qwen-visual-v2"
                    kind = kind.removeprefix("8b_")
                db_path = run / index_dir / "visual-vectors.sqlite"
                with sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True) as db:
                    rows = db.execute("SELECT clip_index, vector FROM vectors WHERE kind=? ORDER BY item_index", (kind,)).fetchall()
                self.documents[leg] = (np.asarray([x[0] for x in rows]), np.stack([np.frombuffer(x[1], "<f4") for x in rows]))
            elif leg.startswith("qwen_"):
                index_path = run / ("qwen-semantic-crops" if leg.startswith("qwen_crop_") else "qwen-semantic")
                with np.load(index_path / (leg + ".npz")) as index:
                    self.documents[leg] = (index["clip_indices"], index["vectors"])
        self.preprocess = dict(np.load(gate_dir / "preprocessing.npz"))
        if any(leg.startswith("qwen_") and not leg.startswith("qwen_visual_") for leg in self.legs) or "text_projection" in self.preprocess:
            self.text = TextEmbedder(run / "models/qwen3-embedding-0.6b", device)
        config = report["selected"]
        dimension = len(self.preprocess["mean"])
        hidden = config["hidden"]
        output_dimension = len(self.preprocess["recipes"]) if "recipes" in self.preprocess else len(self.legs)
        self.gate = (nn.Sequential(nn.Linear(dimension, hidden), nn.GELU(), nn.Linear(hidden, output_dimension))
                     if hidden else nn.Linear(dimension, output_dimension))
        self.gate.load_state_dict(torch.load(gate_dir / "gate.pt", weights_only=True, map_location="cpu"))
        self.gate.eval()
        self.tie_order = np.argsort([clip["sensor_id"] for clip in self.gallery], kind="stable")

    def encode_local(self, text):
        result = {}
        if self.text:
            result["text"] = self.text.encode([text], query=True)
        for size, model in self.visual.items():
            result["visual_" + size] = model.encode([text], "text")
        return result

    async def score(self, client, text):
        async def request(url, data):
            result = await client.post(self.endpoint + url, json=data)
            result.raise_for_status()
            return result.json()["data"][0]
        async def plan():
            payload = {
                "model": "nvidia/nemotron-3.5-lightning-30b-a3b", "temperature": 0,
                "max_tokens": 240, "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}],
            }
            for attempt in range(3):
                response = await client.post(self.endpoint + "/llm/v1/chat/completions", json=payload)
                response.raise_for_status()
                try:
                    return parse_plan(response.json()["choices"][0]["message"]["content"])
                except (ValueError, KeyError, TypeError):
                    if attempt == 2:
                        raise

        tasks = [
            request("/rtvi-cv/api/v1/generate_text_embeddings", {"text_input": "A photo of " + text, "model": ""}),
            request("/rtvi-embed/v1/generate_text_embeddings",
                    {"text_input": [text], "model": "cosmos_embed1_448p_lora8_vitlora20_2stage_6640iter_hf"}),
            asyncio.to_thread(self.encode_local, text),
        ]
        if self.planner:
            tasks.append(plan())
        cv, video, local, *planned = await asyncio.gather(*tasks)
        vector = self.engine.score(np.asarray(cv, dtype=np.float32),
                                   np.asarray(video["embeddings"], dtype=np.float32), variants=True)
        if self.color:
            vector["color_regions"] = self.color.score(text)[None]
        if self.atomic:
            atomic_scores = await asyncio.to_thread(self.atomic.fresh_score, planned[0], self.text)
            vector.update({key: value[None] for key, value in atomic_scores.items()})
        scores = []
        for leg in self.legs:
            if leg in vector:
                scores.append(vector[leg])
            else:
                indices, vectors = self.documents[leg]
                if leg.startswith("qwen_visual_"):
                    modality = "visual_8b" if leg.startswith("qwen_visual_8b_") else "visual_2b"
                else:
                    modality = "text"
                scores.append(score_documents(local[modality], vectors, indices, len(self.gallery)))
        text_features = query_features([text])
        if self.planner:
            text_features = np.column_stack((text_features, [planner_features(planned[0])]))
        features, normalized = gate_features(text_features, scores)
        pre = self.preprocess
        if "text_projection" in pre:
            features = np.column_stack((features, (local["text"] - pre["text_center"]) @ pre["text_projection"]))
        features = ((features - pre["mean"]) / pre["std"]).clip(-8, 8)
        with torch.inference_mode():
            weights = self.gate(torch.from_numpy(features.astype(np.float32))).softmax(-1).numpy()
        if "recipes" in pre:
            weights = weights @ pre["recipes"]
        scores = np.einsum("ql,qlg->qg", weights, normalized)[0]
        order = self.tie_order[np.argsort(-scores[self.tie_order], kind="stable")]
        result = [{"sensor_id": self.gallery[i]["sensor_id"], "score": float(scores[i])} for i in order]
        json.dumps(result)
        return order


async def main(args):
    torch.set_num_threads(2)
    initialized = perf_counter()
    search = FusionSearch(args.run, args.gate, args.device, args.endpoint)
    load_s = perf_counter() - initialized
    timing_path = args.run / ("queries.json" if args.full else "fresh-timing-queries.json")
    queries = json.loads(timing_path.read_text())
    labels = np.load(args.run / "offline-legs/matrices.npz")
    label_rows = {qid: i for i, qid in enumerate(labels["query_ids"])}
    clip_rows = {clip["dataset_id"]: i for i, clip in enumerate(search.gallery)}
    to_label_order = [clip_rows[clip] for clip in labels["clip_ids"]]
    to_label_index = np.argsort(to_label_order)
    checkpoint = args.out.with_suffix(".jsonl")
    timing = [json.loads(line) for line in checkpoint.read_text().splitlines()] if checkpoint.exists() else []
    completed = {record["query_id"] for record in timing}
    planned = queries if args.full else queries[3:]
    if len(completed) != len(timing) or completed - {item["query_id"] for item in planned}:
        raise ValueError("Invalid timing checkpoint")
    async with httpx.AsyncClient(timeout=60) as client:
        warmup = queries[:3]
        for item in warmup:
            await search.score(client, item["query"])
        for item in planned:
            if item["query_id"] in completed:
                continue
            started = perf_counter()
            gallery_ranking = await search.score(client, item["query"])
            elapsed = perf_counter() - started
            row = label_rows[item["query_id"]]
            ranking = to_label_index[gallery_ranking]
            hits = labels["relevant"][row, ranking]
            eligible = np.cumsum(hits) / np.arange(1, len(ranking)+1)
            ap = float(np.sum(eligible[hits]) / labels["relevant"][row].sum())
            timing.append({"query_id": item["query_id"], "time_s": elapsed, "ap": ap,
                           "ranking": ranking.tolist(),
                           "domain": str(labels["domains"][row]), "split": str(labels["split"][row])})
            with checkpoint.open("a") as stream:
                stream.write(json.dumps(timing[-1]) + "\n")
            if len(timing) % 50 == 0:
                print(json.dumps({"completed": len(timing), "mean_s": np.mean([x["time_s"] for x in timing])}), flush=True)
    values = [x["time_s"] for x in timing]
    report = {"queries": len(values), "mean_s": float(np.mean(values)), "p50_s": float(np.median(values)),
              "p95_s": float(np.percentile(values, 95)), "load_s": load_s,
              "map": 100 * float(np.mean([x["ap"] for x in timing])),
              "latency_scope": "Fresh query through concurrent HTTP and local encoders, exact retrieval, learned fusion, clip sorting and JSON serialization",
              "excluded": "Cold model and index load, external ingress, thumbnails and media downloads",
              "query_cache": False, "critic": False, "reranker": False,
              "ranking_axis": labels["clip_ids"].tolist(), "per_query": timing}
    temporary = args.out.with_suffix(".tmp.json")
    temporary.write_text(json.dumps(report))
    temporary.replace(args.out)
    print(json.dumps({k: v for k, v in report.items() if k not in ("per_query", "ranking_axis")}), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("run", "gate", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--device", default="cuda:1")
    endpoint = os.environ.get("VSS_FUSION_ENDPOINT")
    parser.add_argument("--endpoint", default=endpoint, required=not endpoint,
                        help="Deployment base URL serving RT-CV, RT-Embed and the planner")
    parser.add_argument("--full", action="store_true")
    asyncio.run(main(parser.parse_args()))
