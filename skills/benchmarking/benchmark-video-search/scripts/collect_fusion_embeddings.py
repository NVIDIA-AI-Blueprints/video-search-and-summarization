# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Checkpoint text embeddings for offline retrieval experiments, not latency claims."""
from __future__ import annotations
import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import time
import numpy as np
import httpx


async def main(args):
    queries = json.loads(args.queries.read_text())
    db = sqlite3.connect(args.output)
    db.execute("CREATE TABLE IF NOT EXISTS embeddings (leg TEXT, text TEXT, vector BLOB, seconds REAL, PRIMARY KEY(leg,text))")
    done = set(db.execute("SELECT leg,text FROM embeddings"))
    items = [(leg, q["query"]) for q in queries for leg in args.legs.split(",") if (leg, q["query"]) not in done]
    items = list(dict.fromkeys(items))
    sem = asyncio.Semaphore(args.concurrency)
    started = time.perf_counter()
    count = 0
    async with httpx.AsyncClient(timeout=90) as client:
        async def one(leg, text):
            nonlocal count
            async with sem:
                for attempt in range(4):
                    try:
                        tick = time.perf_counter()
                        if leg.startswith("cv"):
                            url = args.cv.rstrip("/") + "/api/v1/generate_text_embeddings"
                            payload = {"text_input": ("A photo of " + text) if leg == "cvphoto" else text, "model": ""}
                        else:
                            url = args.video.rstrip("/") + "/v1/generate_text_embeddings"
                            payload = {"text_input": [text], "model": args.model}
                        response = await client.post(url, json=payload)
                        response.raise_for_status()
                        data = response.json()["data"][0]
                        arr = np.asarray(data if leg.startswith("cv") else data["embeddings"], dtype=np.float32)
                        if arr.shape != ((1152,) if leg.startswith("cv") else (768,)) or not np.isfinite(arr).all():
                            raise ValueError("Invalid embedding")
                        elapsed = time.perf_counter() - tick
                        arr /= np.linalg.norm(arr)
                        db.execute("INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?)", (leg, text, arr.tobytes(), elapsed))
                        count += 1
                        if count % 100 == 0:
                            db.commit()
                            print(json.dumps({"completed": count, "pending_at_start": len(items), "wall_s": time.perf_counter() - started}), flush=True)
                        break
                    except Exception:
                        if attempt == 3:
                            raise
                        await asyncio.sleep(2 ** attempt)
        await asyncio.gather(*(one(*item) for item in items))
    db.commit()
    db.close()
    print(json.dumps({"complete": True, "collected": count, "wall_s": time.perf_counter() - started}), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--queries", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--concurrency", type=int, default=4)
    p.add_argument("--legs", default="cv,video")
    p.add_argument("--cv", default="http://172.31.8.248:7777/rtvi-cv")
    p.add_argument("--video", default="http://172.31.8.248:7777/rtvi-embed")
    p.add_argument("--model", default="cosmos_embed1_448p_lora8_vitlora20_2stage_6640iter_hf")
    asyncio.run(main(p.parse_args()))
