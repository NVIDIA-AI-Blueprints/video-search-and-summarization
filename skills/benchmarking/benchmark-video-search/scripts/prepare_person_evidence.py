# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Prepare query-independent, same-track contact sheets from raw detections."""
from __future__ import annotations
import argparse
from collections import defaultdict
import gzip
import json
from pathlib import Path
import cv2
from PIL import Image


def main(args):
    args.output.mkdir(exist_ok=True, parents=True)
    gallery = json.loads((args.gallery / "gallery.json").read_text())
    source_index = {v["video_name"]: i for i, v in enumerate(gallery["clips"])}
    groups = defaultdict(list)
    with gzip.open(args.archive, "rt") as stream:
        for line in stream:
            doc = json.loads(line)["_source"]
            ci = source_index[doc["sensorId"]]
            seconds = float(doc["timestamp"][17:23])
            for obj in doc.get("objects", []):
                bb = obj.get("bbox", {})
                coords = [bb.get(k, 0) for k in ("leftX", "topY", "rightX", "bottomY")]
                area = max(0, coords[2] - coords[0]) * max(0, coords[3] - coords[1])
                if obj.get("type") != "Person" or area < 400:
                    continue
                groups[ci, str(obj["id"])].append({"seconds": seconds, "bbox": coords, "confidence": obj.get("confidence", 0), "area": area})
    requests = defaultdict(list)
    for (ci, track), records in groups.items():
        if len(records) < 8 or max(x["confidence"] for x in records) < .65:
            continue
        # Four temporal bins, with one high-quality observation in each bin.
        low, high = min(x["seconds"] for x in records), max(x["seconds"] for x in records)
        bins = {}
        for rec in records:
            bucket = min(3, int((rec["seconds"] - low) / max(high - low, .001) * 4))
            quality = rec["confidence"] * rec["area"] ** .5
            if bucket not in bins or quality > bins[bucket][0]:
                bins[bucket] = quality, rec
        requests[ci].append({"track": track, "observations": [bins[b][1] for b in sorted(bins)], "n_observations": len(records)})
    manifest = []
    for ci, tracks in sorted(requests.items()):
        video = args.clips / (gallery["clips"][ci]["video_name"] + ".mp4")
        cap = cv2.VideoCapture(str(video))
        fps = cap.get(cv2.CAP_PROP_FPS)
        if fps <= 0:
            raise ValueError("Video cannot be decoded")
        pending = defaultdict(list)
        images = defaultdict(list)
        for ti, track in enumerate(tracks):
            for obs in track["observations"]:
                pending[int(round(obs["seconds"] * fps))].append((ti, obs))
        frame_number = 0
        while pending:
            ok, frame = cap.read()
            if not ok:
                break
            for ti, obs in pending.pop(frame_number, []):
                x1, y1, x2, y2 = obs["bbox"]
                # Small context margin; do not stretch the person's aspect.
                padx, pady = (x2 - x1) * .07, (y2 - y1) * .04
                x1, x2 = max(0, int(x1 - padx)), min(frame.shape[1], int(x2 + padx))
                y1, y2 = max(0, int(y1 - pady)), min(frame.shape[0], int(y2 + pady))
                if x2 > x1 and y2 > y1:
                    images[ti].append(Image.fromarray(cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)))
            frame_number += 1
        cap.release()
        for ti, track in enumerate(tracks):
            crops = images[ti]
            if not crops:
                continue
            name = f"person-{ci:03d}-{ti:03d}.jpg"
            canvas = Image.new("RGB", (768, 768), (128, 128, 128))
            for k, image in enumerate(crops[:4]):
                image.thumbnail((380, 380))
                left, top = (k % 2) * 384 + (384 - image.width) // 2, (k // 2) * 384 + (384 - image.height) // 2
                canvas.paste(image, (left, top))
            canvas.save(args.output / name, quality=90)
            manifest.append({"clip_index": ci, "track_id": track["track"], "image": name, "n_observations": track["n_observations"], "selected_observations": track["observations"]})
        print(json.dumps({"clips_done": ci + 1, "contact_sheets": len(manifest)}), flush=True)
    (args.output / "manifest.json").write_text(json.dumps({"query_independent": True, "labels_used": False, "people": manifest}, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for name in ("gallery", "archive", "clips", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    main(p.parse_args())
