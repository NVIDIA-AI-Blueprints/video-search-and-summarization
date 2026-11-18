# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Query-blind ingestion-time appearance annotations for tracked people."""
from __future__ import annotations
import argparse
import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import time
import httpx

PROMPT = """This contact sheet shows up to four observations of THE SAME tracked person at different times. Describe that one person's visible appearance for an image-search index. Never interpret the tiles as multiple people. Rely only on visible evidence. Use 'unknown' for unclear, occluded or too-small details; never guess a colour, garment, object or demographic characteristic. Do not infer an occupation. Ignore other people in the background.
Return a compact JSON object with exactly these keys and string values: upper_clothing (type, colours, pattern, sleeve length if visible), lower_clothing (type and colours), footwear (type and colours), headwear (type and colour, or none/unknown), hair (visible style/colour or unknown), facial_features (visible beard, glasses, mask or unknown), carried_items (backpack, handbag or handheld objects, with visible colours), viewpoint (front, back, side, mixed or unknown), posture, description (one precise natural sentence about the supported visual attributes). If observations disagree, say mixed instead of inventing a consistent attribute. No names or identifiers. No task explanation."""


def main(args):
    manifest = json.loads((args.evidence / "manifest.json").read_text())["people"]
    db = sqlite3.connect(args.output)
    db.execute("CREATE TABLE IF NOT EXISTS people (image TEXT PRIMARY KEY, clip_index INTEGER, track_id TEXT, response TEXT, seconds REAL, image_sha256 TEXT, prompt_sha256 TEXT, media_sha256 TEXT, transport TEXT)")
    done = {x[0] for x in db.execute("select image from people")}
    count = 0
    with httpx.Client(timeout=180) as client:
        for person in manifest:
            if person["image"] in done:
                continue
            image_path = args.evidence / person["image"]
            image = image_path.read_bytes()
            # Synthetic RGB bars exposed colour corruption in this service's
            # image_url path (both JPEG and PNG); video_url passed exactly.
            # Isolated client workaround: encode this same sheet as a short
            # video. Retain original images and record the actual media hash.
            video_path = args.output.parent / "person-video-input" / (image_path.stem + ".mp4")
            video_path.parent.mkdir(exist_ok=True)
            if not video_path.exists():
                subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-i", str(image_path), "-t", "1", "-r", "2", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "12", "-pix_fmt", "yuv420p", str(video_path)], check=True)
            video = video_path.read_bytes()
            payload = {"model": args.model, "temperature": 0, "max_tokens": 420, "messages": [{"role": "user", "content": [{"type": "text", "text": PROMPT}, {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + base64.b64encode(video).decode()}}]}], "num_frames_per_second_or_fixed_frames_chunk": 2, "use_fps_for_chunking": False}
            for attempt in range(4):
                try:
                    started = time.perf_counter()
                    res = client.post(args.endpoint + "/v1/chat/completions", json=payload)
                    res.raise_for_status()
                    content = res.json()["choices"][0]["message"]["content"]
                    if not isinstance(content, str) or not content.strip():
                        raise ValueError("Empty appearance annotation")
                    db.execute("insert or replace into people values (?,?,?,?,?,?,?,?,?)", (person["image"], person["clip_index"], person["track_id"], content, time.perf_counter() - started, hashlib.sha256(image).hexdigest(), hashlib.sha256(PROMPT.encode()).hexdigest(), hashlib.sha256(video).hexdigest(), "video_url-contact-sheet-v2"))
                    db.commit()
                    count += 1
                    print(json.dumps({"new_people": count, "previous_people": len(done), "total_people": len(manifest), "seconds": time.perf_counter() - started}), flush=True)
                    break
                except Exception as e:
                    if attempt == 3:
                        raise
                    print(json.dumps({"retry": attempt + 1, "error_type": type(e).__name__}), flush=True)
                    time.sleep(2 ** attempt)
            if args.limit and count >= args.limit:
                break


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--evidence", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--endpoint", default="http://172.31.8.248:7777/rtvi-vlm")
    p.add_argument("--model", default="nim_nvidia_cosmos3-nano-reasoner_modelopt-fp8-final_format_fix")
    main(p.parse_args())
