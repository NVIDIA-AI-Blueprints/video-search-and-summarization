# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Index videos and person crops with an independent multimodal embedding model."""

import argparse
import json
from pathlib import Path
import sqlite3
from time import perf_counter

import cv2
import numpy as np
from PIL import Image
import torch
from transformers import Qwen3VLModel, Qwen3VLProcessor
from transformers.video_utils import VideoMetadata

from qwen_semantic_fusion import score_documents, select_fusion
from semantic_experiment import join_order, metrics, score_ap
from semantic_retrieval import query_features

DOCUMENT_INSTRUCTION = "Represent the user's input."
QUERY_INSTRUCTION = "Given a video search query, retrieve video clips that visually match the requested appearance, scene or action."


class VisualEmbedder:
    def __init__(self, directory, device):
        self.device = device
        self.processor = Qwen3VLProcessor.from_pretrained(directory, local_files_only=True)
        self.processor.tokenizer.padding_side = "left"
        self.model = Qwen3VLModel.from_pretrained(
            directory, local_files_only=True, dtype=torch.bfloat16,
            attn_implementation="sdpa",
        ).to(device).eval()

    @torch.inference_mode()
    def encode(self, items, kind):
        prompts = []
        for item in items:
            instruction = QUERY_INSTRUCTION if kind == "text" else DOCUMENT_INSTRUCTION
            if kind == "video_text":
                content = [{"type": "video", "video": "media"}, {"type": "text", "text": item[2]}]
            else:
                content = [{"type": kind, kind: item if kind == "text" else "media"}]
            conversation = [
                {"role": "system", "content": [{"type": "text", "text": instruction}]},
                {"role": "user", "content": content},
            ]
            prompts.append(self.processor.apply_chat_template(
                conversation, add_generation_prompt=True, tokenize=False,
            ))
        media = {}
        if kind == "image":
            media["images"] = items
        elif kind in ("video", "video_text"):
            media["videos"] = [item[0] for item in items]
            media["video_metadata"] = [item[1] for item in items]
            media["do_sample_frames"] = False
        batch = self.processor(text=prompts, padding=True, return_tensors="pt", **media).to(self.device)
        hidden = self.model(**batch, use_cache=False).last_hidden_state[:, -1]
        return torch.nn.functional.normalize(hidden.float(), dim=-1).cpu().numpy()


def video_frames(path, count=12):
    capture = cv2.VideoCapture(str(path))
    try:
        total = int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
        fps = capture.get(cv2.CAP_PROP_FPS)
        if total <= 0 or fps <= 0:
            raise ValueError(f"Missing video timing metadata for {path.name}")
        positions = np.linspace(0, total - 1, count).astype(int).tolist()
        frames = []
        for position in positions:
            capture.set(cv2.CAP_PROP_POS_FRAMES, int(position))
            ok, frame = capture.read()
            if not ok:
                raise ValueError(f"Cannot decode frame {position} of {path.name}")
            height, width = frame.shape[:2]
            scale = min(1, 448/max(height, width))
            if scale < 1:
                frame = cv2.resize(frame, (round(width * scale), round(height * scale)), interpolation=cv2.INTER_AREA)
            frames.append(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        return np.stack(frames), VideoMetadata(total, fps=fps, duration=total / fps, frames_indices=positions)
    finally:
        capture.release()


def index_documents(db, embedder, gallery, args):
    db.execute("""CREATE TABLE IF NOT EXISTS vectors (
        kind TEXT, item_index INTEGER, clip_index INTEGER, vector BLOB,
        PRIMARY KEY(kind, item_index)
    )""")
    complete = {(kind, index) for kind, index in db.execute("SELECT kind,item_index FROM vectors")}
    descriptions = {}
    if args.captioned_video:
        export = json.loads((args.run / "semantic-index/caption-documents.json").read_text())
        for entry in export["documents"]:
            if entry["kind"] in ("scene", "event"):
                descriptions.setdefault(entry["clip_index"], []).append(entry["text"])
    kind = "video_text" if args.captioned_video else "video"
    sources = [(kind, [(index, args.clips / (clip["video_name"] + ".mp4"))
                      for index, clip in enumerate(gallery[:args.limit])])]
    if args.crops:
        manifest = json.loads((args.crops / "manifest.json").read_text())["people"]
        sources.append(("image", [(item["clip_index"], args.crops / item["image"]) for item in manifest]))
    for kind, documents in sources:
        started = perf_counter()
        for index, (clip, path) in enumerate(documents):
            if (kind, index) in complete:
                continue
            if kind in ("video", "video_text"):
                value = video_frames(path)
                if kind == "video_text":
                    value = (*value, " ".join(descriptions.get(clip, [])))
            else:
                with Image.open(path) as image:
                    value = image.convert("RGB")
                    value.thumbnail((448, 448))
            vector = embedder.encode([value], kind)[0]
            db.execute("INSERT INTO vectors VALUES (?, ?, ?, ?)", (kind, index, clip, vector.astype("<f4").tobytes()))
            db.commit()
            if index % 25 == 0:
                print(json.dumps({"kind": kind, "indexed": index+1, "total": len(documents),
                                  "elapsed": perf_counter()-started}), flush=True)


def evaluate(db, embedder, args, gallery):
    run, output = args.run, args.output
    labels = np.load(run / "offline-legs/matrices.npz")
    axis = np.load(run / "vector-photo/selected-fusion.npz")
    lookup = {row["query_id"]: row["query"] for row in json.loads((run / "queries.json").read_text())}
    queries = [lookup[query_id] for query_id in labels["query_ids"]]
    cache = output / "query-vectors.npy"
    if cache.exists():
        query_vectors = np.load(cache)
    else:
        unique = list(dict.fromkeys(queries))
        indices = {text: index for index, text in enumerate(unique)}
        batches = [embedder.encode(unique[i:i+64], "text") for i in range(0, len(unique), 64)]
        query_vectors = np.concatenate(batches)[[indices[q] for q in queries]]
        np.save(cache, query_vectors)
    gallery_order = join_order([x["dataset_id"] for x in gallery], labels["clip_ids"])
    alignment = np.ix_(join_order(axis["query_ids"], labels["query_ids"]), join_order(axis["clip_ids"], labels["clip_ids"]))
    with np.load(run / "vector-photo/pool-scores.npz") as vectors:
        scores = {key: vectors[key][alignment] for key in ("video", "frame_max", "track_lme0.005", "track_lme0.01")}
    counts = dict(db.execute("SELECT kind,count(*) FROM vectors GROUP BY kind"))
    for kind, count in counts.items():
        if args.video_only and kind != "video":
            continue
        if kind in ("video", "video_text") and count != len(gallery):
            raise ValueError("Full video leg is incomplete")
        rows = list(db.execute("SELECT clip_index,vector FROM vectors WHERE kind=? ORDER BY item_index", (kind,)))
        indices = np.asarray([row[0] for row in rows])
        vectors = np.stack([np.frombuffer(row[1], "<f4") for row in rows])
        scores["qwen_visual_" + args.leg_suffix + kind] = score_documents(query_vectors, vectors, indices, len(gallery))[:, gallery_order]
    text_path = run / "qwen-semantic/scores.npz"
    if text_path.exists():
        with np.load(text_path) as text:
            order = np.ix_(join_order(text["query_ids"], labels["query_ids"]), join_order(text["clip_ids"], labels["clip_ids"]))
            scores.update({name: text[name][order] for name in text.files if name.startswith("qwen_")})
    dev = labels["split"] == "dev"
    selected, fused, vector = select_fusion(scores, query_features(queries), labels["relevant"], dev)
    scores.update({"fusion": fused, "fusion_without_extra_legs": vector})
    aps = {key: score_ap(value, labels["relevant"]) for key, value in scores.items()}
    aps["original_routed"] = labels["native_ap393"][2]
    report = {"selected": selected, "metrics": {name: metrics(ap, labels["split"], labels["domains"])
                                               for name, ap in aps.items()},
              "latency_measured": False, "critic": False, "reranker": False}
    np.savez_compressed(output / "scores.npz", query_ids=labels["query_ids"], clip_ids=labels["clip_ids"], **scores)
    (output / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report["metrics"]["fusion"]), flush=True)


def main(args):
    cv2.setNumThreads(1)
    args.output.mkdir(parents=True, exist_ok=True)
    gallery = json.loads((args.run / "gallery/gallery.json").read_text())["clips"]
    embedder = VisualEmbedder(args.model, args.device)
    database = args.database or args.output / "visual-vectors.sqlite"
    with sqlite3.connect(database) as db:
        if not args.evaluate_only:
            index_documents(db, embedder, gallery, args)
        if args.limit == len(gallery):
            evaluate(db, embedder, args, gallery)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key in ("run", "model", "clips", "output"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--crops", type=Path)
    parser.add_argument("--database", type=Path)
    parser.add_argument("--evaluate-only", action="store_true")
    parser.add_argument("--video-only", action="store_true")
    parser.add_argument("--captioned-video", action="store_true")
    parser.add_argument("--leg-suffix", default="")
    parser.add_argument("--device", default="cuda:1")
    parser.add_argument("--limit", type=int, default=393)
    main(parser.parse_args())
