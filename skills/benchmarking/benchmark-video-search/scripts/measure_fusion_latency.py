# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fresh serial warm-process E2E timing: no saved query vectors or plans."""
from __future__ import annotations
import argparse
import asyncio
import json
from pathlib import Path
import time
import httpx
import numpy as np
from collect_fusion_plans import SYSTEM, parse_plan
from experiment_vector_fusion import APPEARANCE, ACTION, normalise
from fusion_vector_engine import FusionVectorEngine


async def main(args):
    engine = FusionVectorEngine(args.gallery)
    selected = json.loads(args.report.read_text())["selection"]
    queries = json.loads(args.queries.read_text())
    # This file contains only query text and opaque query ids, never labels.
    tie_order = np.argsort([x["sensor_id"] for x in engine.manifest["clips"]], stable=True)
    records = []
    async with httpx.AsyncClient(timeout=120) as client:
        async def embed(text, leg):
            if leg == "cv":
                url, payload = args.cv + "/api/v1/generate_text_embeddings", {"text_input": text, "model": ""}
            else:
                url, payload = args.video + "/v1/generate_text_embeddings", {"text_input": [text], "model": args.video_model}
            res = await client.post(url, json=payload)
            res.raise_for_status()
            data = res.json()["data"][0]
            return np.asarray(data if leg == "cv" else data["embeddings"], np.float32)
        async def plan(text):
            res = await client.post(args.llm + "/v1/chat/completions", json={"model": args.llm_model, "temperature": 0, "max_tokens": 240, "chat_template_kwargs": {"enable_thinking": False}, "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": text}]})
            res.raise_for_status()
            return parse_plan(res.json()["choices"][0]["message"]["content"])
        async def search(text):
            started = time.perf_counter()
            planning = selected["type"] == "agentic" or selected.get("leg", selected.get("name", "")).startswith("attribute_")
            tasks = [embed(("A photo of " if args.photo else "") + text, "cv"), embed(text, "video")]
            if planning:
                tasks.append(plan(text))
            results = await asyncio.gather(*tasks)
            vectors_done = time.perf_counter()
            cv, video = results[:2]
            outputs = engine.score(cv, video, variants=True)
            if planning and results[2]["attributes"]:
                phrases = await asyncio.gather(*(embed("A photo of a person with " + p + ".", "cv") for p in results[2]["attributes"]))
                outputs.update({k: v[None, :] for k, v in engine.score_attributes(np.stack(phrases)).items()})
            if selected["type"] == "single":
                scores = outputs.get(selected["name"], outputs["frame_max"])[0]
            else:
                key = selected["leg"]
                if key not in outputs:
                    outputs[key] = outputs["frame_max"]
                a, v = normalise(outputs[key], selected["norm"])[0], normalise(outputs["video"], selected["norm"])[0]
                if selected["type"] == "fixed":
                    weight = selected["weight"]
                elif selected["type"] == "query-soft":
                    wa, wm, we = selected["weights"]
                    weight = (wm if ACTION.search(text) else wa) if APPEARANCE.search(text) else we
                else:
                    p = results[2]
                    weight = np.clip(p["event_weight"] / max(p["event_weight"] + p["appearance_weight"], 1e-6) + selected["offset"], 0, 1)
                scores = (1 - weight) * a + weight * v
            order = tie_order[np.argsort(-scores[tie_order], stable=True)]
            # Return complete ranked clips with opaque source identifiers.
            payload = [{"sensor_id": engine.manifest["clips"][int(i)]["sensor_id"], "score": float(scores[i])} for i in order if np.isfinite(scores[i])]
            encoded = json.dumps(payload)
            return {"seconds": time.perf_counter() - started, "initial_embeddings_and_plan_s": vectors_done - started, "result_count": len(payload), "serialized_bytes": len(encoded)}
        for index, item in enumerate(queries):
            result = await search(item["query"])
            if index >= args.warmup:
                records.append({"query_id": item["query_id"], **result})
            if index % 20 == 0:
                print(json.dumps({"fresh_queries": index + 1, "last_seconds": result["seconds"]}), flush=True)
    seconds = np.array([x["seconds"] for x in records])
    report = {"mean_s": float(seconds.mean()), "median_s": float(np.median(seconds)), "p95_s": float(np.quantile(seconds, .95)), "max_s": float(seconds.max()), "measured_queries": len(records), "warmup_queries": args.warmup, "selection": selected, "query_result_cache": False, "saved_query_vectors_used": False, "saved_query_plans_used": False, "includes": ["fresh direct HTTP query embedding calls", "fresh planner and phrase embeddings where selected", "exact vector scoring", "fusion", "ranking", "ranked ID JSON serialization"], "excludes": ["warm process initialization", "SSH control connection", "client-to-search HTTP transport", "video thumbnail downloads"], "records": records}
    args.output.write_text(json.dumps(report, indent=2))
    print(json.dumps({k: v for k, v in report.items() if k != "records"}), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("gallery", "queries", "report", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--warmup", type=int, default=3)
    p.add_argument("--photo", action="store_true")
    p.add_argument("--cv", default="http://172.31.8.248:7777/rtvi-cv")
    p.add_argument("--video", default="http://172.31.8.248:7777/rtvi-embed")
    p.add_argument("--video-model", default="cosmos_embed1_448p_lora8_vitlora20_2stage_6640iter_hf")
    p.add_argument("--llm", default="http://172.31.8.248:7777/llm")
    p.add_argument("--llm-model", default="nvidia/nemotron-3.5-lightning-30b-a3b")
    asyncio.run(main(p.parse_args()))
