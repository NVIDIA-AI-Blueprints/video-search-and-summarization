# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Query-only fusion planning and atomic phrase embedding, resumable.

Only query text enters the planner. No labels, gallery identities, answers,
rankings, filenames, or benchmark domains are available to it.
"""
from __future__ import annotations
import argparse
import asyncio
import json
from pathlib import Path
import sqlite3
import time
import httpx
import numpy as np

SYSTEM = """Extract visual search evidence from the user's query. Return only a JSON object:
{"person_subject":true,"attributes":["up to four short appearance phrases"],"actions":["short action phrases"],"relations":["short scene or spatial phrases"],"appearance_weight":0.0,"event_weight":1.0}
Keep the complete original meaning, but never invent a requirement. person_subject is true only when the query requests a person (including an implicit wearer in clothing-only descriptions). Attributes describe THAT PERSON'S clothing, colours, accessories, visible physical appearance, viewpoint or body posture. Each attribute is one requested fact. Never put fire, vehicles, buildings, vegetation, scenery or an unrelated object's colour in attributes. If person_subject is false, attributes MUST be empty and appearance_weight MUST be 0. Actions describe what happens. Relations describe requested surroundings or interaction with objects. Extract at most four attributes, combining tightly linked words such as 'long-sleeved blue shirt'. Do not split a garment's colour from the garment. No attribute is appropriate when none was requested. Weights indicate how essential appearance versus event/scene evidence is to satisfy the query; both may be high for mixed queries. Never classify a query by its origin or suggest particular videos. Do not answer the query or judge any video.
Examples: 'orange fire beside a road' has person_subject=false and attributes=[]; 'blue coat and brown shoes' has person_subject=true and attributes=['blue coat','brown shoes']; 'a person in a red jacket carrying a box' has attributes=['red jacket'], actions=['carrying a box']."""


def parse_plan(text):
    start, end = text.find("{"), text.rfind("}")
    result = json.loads(text[start:end + 1])
    if not isinstance(result.get("person_subject"), bool):
        raise ValueError("Missing person-subject decision")
    for key in ("attributes", "actions", "relations"):
        # A model may omit an empty optional evidence list. The omission adds
        # no requested fact; normalize it to empty instead of crashing a run.
        result.setdefault(key, [])
        if not isinstance(result.get(key), list) or not all(isinstance(x, str) for x in result[key]):
            raise ValueError("Invalid plan")
        result[key] = [x.strip() for x in result[key] if x.strip()][:4]
    for key in ("appearance_weight", "event_weight"):
        result[key] = max(0., min(1., float(result[key])))
    if not result["person_subject"]:
        result["attributes"] = []
        result["appearance_weight"] = 0.
        result["event_weight"] = 1.
    return result


async def main(args):
    db = sqlite3.connect(args.output)
    db.execute("CREATE TABLE IF NOT EXISTS plans (query_id TEXT PRIMARY KEY, query TEXT, plan TEXT, seconds REAL, response TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS phrases (text TEXT PRIMARY KEY, vector BLOB, seconds REAL)")
    phrases = {row[0] for row in db.execute("select text from phrases")}
    done = {row[0] for row in db.execute("select query_id from plans")}
    qs = [x for x in json.loads(args.queries.read_text()) if x["query_id"] not in done]
    if args.limit:
        qs = qs[:args.limit]
    sem = asyncio.Semaphore(args.concurrency)
    embed_sem = asyncio.Semaphore(2)
    locks = {}
    count = 0
    async with httpx.AsyncClient(timeout=120) as client:
        async def embed(phrase):
            locks.setdefault(phrase, asyncio.Lock())
            async with locks[phrase]:
                if phrase in phrases:
                    return
                async with embed_sem:
                    tick = time.perf_counter()
                    res = await client.post(args.cv + "/api/v1/generate_text_embeddings", json={"text_input": "A photo of a person with " + phrase + ".", "model": ""})
                    res.raise_for_status()
                    arr = np.asarray(res.json()["data"][0], np.float32)
                    if arr.shape != (1152,) or not np.isfinite(arr).all():
                        raise ValueError("Invalid phrase vector")
                    arr /= np.linalg.norm(arr)
                    db.execute("insert or replace into phrases values (?,?,?)", (phrase, arr.tobytes(), time.perf_counter() - tick))
                    phrases.add(phrase)
        async def one(item):
            nonlocal count
            async with sem:
                for attempt in range(4):
                    try:
                        tick = time.perf_counter()
                        payload = {"model": args.model, "temperature": 0, "max_tokens": 240, "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": item["query"]}], "chat_template_kwargs": {"enable_thinking": False}}
                        res = await client.post(args.llm + "/v1/chat/completions", json=payload)
                        res.raise_for_status()
                        response = res.json()["choices"][0]["message"]["content"]
                        plan = parse_plan(response)
                        elapsed = time.perf_counter() - tick
                        await asyncio.gather(*(embed(x) for x in plan["attributes"]))
                        db.execute("insert or replace into plans values (?,?,?,?,?)", (item["query_id"], item["query"], json.dumps(plan), elapsed, response))
                        db.commit()
                        count += 1
                        if count % 25 == 0:
                            print(json.dumps({"completed": count, "pending_at_start": len(qs), "phrases": len(phrases)}), flush=True)
                        break
                    except Exception as e:
                        if attempt == 3:
                            raise
                        print(json.dumps({"query_id": item["query_id"], "retry": attempt + 1, "error": type(e).__name__}), flush=True)
                        await asyncio.sleep(2 ** attempt)
        await asyncio.gather(*(one(q) for q in qs))
    db.commit()
    print(json.dumps({"complete": True, "new_plans": count, "total_phrases": len(phrases)}), flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--queries", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--llm", default="http://172.31.8.248:7777/llm")
    p.add_argument("--model", default="nvidia/nemotron-3.5-lightning-30b-a3b")
    p.add_argument("--cv", default="http://172.31.8.248:7777/rtvi-cv")
    asyncio.run(main(p.parse_args()))
