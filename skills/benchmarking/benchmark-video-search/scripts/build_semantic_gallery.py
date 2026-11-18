# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Build a query-independent semantic retrieval index from gallery video.

Captioning is ingestion-time only. No queries, labels, desired attributes or
candidate rankings are supplied to the model. This is not a query-time critic.
"""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import time
import httpx

PROMPT = """Describe only what is visibly supported in this short video, for a searchable video catalogue. Do not speculate about intent or events not shown. Return one JSON object with these keys:
scene: the physical setting, visible objects and spatial relationships;
events: a list of the visible actions and changes over time, including who does what to whom;
people: a list with one object for each distinguishable main person. Each object contains appearance (visible clothing colours and types, footwear, bags, headwear, viewpoint and posture) and actions. Keep each person's attributes separate. If a detail is too small or unclear, omit it instead of guessing.
Be specific about the visual evidence. Do not add names, identifiers, inferred occupations, or an explanation of this task. Output at most 350 words."""


def main(args):
    args.output.parent.mkdir(exist_ok=True, parents=True)
    db = sqlite3.connect(args.output)
    db.execute("CREATE TABLE IF NOT EXISTS captions (clip_index INTEGER PRIMARY KEY, video_sha256 TEXT, response TEXT, seconds REAL, prompt_sha256 TEXT)")
    gallery = json.loads((args.gallery / "gallery.json").read_text())
    done = {row[0] for row in db.execute("select clip_index from captions")}
    with httpx.Client(timeout=240) as client:
        for index, clip in enumerate(gallery["clips"]):
            if index in done:
                continue
            video = (args.clips / (clip["video_name"] + ".mp4")).read_bytes()
            # Filenames and dataset labels are never sent to the model.
            payload = {"model": args.model, "temperature": 0, "max_tokens": 700, "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT}, {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + base64.b64encode(video).decode()}}]}], "num_frames_per_second_or_fixed_frames_chunk": 12, "use_fps_for_chunking": False}
            for attempt in range(4):
                try:
                    started = time.perf_counter()
                    response = client.post(args.endpoint.rstrip("/") + "/v1/chat/completions", json=payload)
                    response.raise_for_status()
                    data = response.json()
                    content = data["choices"][0]["message"]["content"]
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("Empty caption")
                    elapsed = time.perf_counter() - started
                    db.execute("insert or replace into captions values (?,?,?,?,?)", (index, hashlib.sha256(video).hexdigest(), content, elapsed, hashlib.sha256(PROMPT.encode()).hexdigest()))
                    db.commit()
                    print(json.dumps({"complete": index + 1, "total": len(gallery["clips"]), "seconds": elapsed, "response_chars": len(content)}), flush=True)
                    break
                except Exception as e:
                    if attempt == 3:
                        raise
                    print(json.dumps({"retry_clip": index, "attempt": attempt + 1, "error_type": type(e).__name__}), flush=True)
                    time.sleep(2 ** attempt)
            if args.limit and index + 1 >= args.limit:
                break
    db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for key in ("gallery", "clips", "output"):
        p.add_argument("--" + key, type=Path, required=True)
    p.add_argument("--endpoint", default="http://172.31.8.248:7777/rtvi-vlm")
    p.add_argument("--model", default="nim_nvidia_cosmos3-nano-reasoner_modelopt-fp8-final_format_fix")
    p.add_argument("--limit", type=int, default=0)
    main(p.parse_args())
