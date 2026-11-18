# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Run dependent fusion experiments once the complete indexes are available."""

import argparse
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time


def wait_for_file(path, unit):
    while not path.is_file():
        active = subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode
        if active and not path.is_file():
            raise RuntimeError(f"{unit} stopped before producing {path.name}")
        time.sleep(15)


def wait_for_rows(path, statement, expected, unit):
    while True:
        count = 0
        if path.is_file():
            with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
                count = db.execute(statement).fetchone()[0]
        if count == expected:
            return
        active = subprocess.run(["systemctl", "is-active", "--quiet", unit], check=False).returncode
        if count > expected or active:
            raise RuntimeError(f"{unit} has {count}/{expected} rows in {path.name}")
        time.sleep(15)


def invoke(script, *args):
    command = [sys.executable, str(Path(__file__).with_name(script)), *map(str, args)]
    subprocess.run(command, check=True)


def main(args):
    run = args.run
    nclips = len(json.loads((run / "gallery/gallery.json").read_text())["clips"])
    npeople = len(json.loads((run / "person-evidence/manifest.json").read_text())["people"])
    if args.stage == "video":
        database = run / "qwen-visual-v2/visual-vectors.sqlite"
        wait_for_rows(database, "SELECT COUNT(*) FROM vectors WHERE kind='video'", nclips,
                      "vss-fusion-qwen-visual-20261119")
        videos = run / "qwen-visual-v2-video-only"
        invoke("qwen_visual_fusion.py", "--run", run, "--model", run / "models/qwen3-vl-embedding-2b",
               "--clips", args.clips, "--output", videos, "--database", database,
               "--evaluate-only", "--video-only")
        gate = run / "learn-fusion-video-v2"
        invoke("learn_retrieval_fusion.py", "--run", run, "--input", videos / "scores.npz", "--out", gate, "--planner")
        invoke("run_fresh_fusion.py", "--run", run, "--gate", gate, "--out", run / "fresh-fusion-video-v2.json")
    else:
        wait_for_rows(run / "person-annotations-video.sqlite", "SELECT COUNT(*) FROM people", npeople,
                      "vss-fusion-person-video-20261119")
        invoke("semantic_index.py", "--run", run, "--crops")
        crops = run / "qwen-semantic-crops"
        crops.mkdir(exist_ok=True)
        shutil.copyfile(run / "qwen-semantic/query-vectors.npy", crops / "query-vectors.npy")
        invoke("qwen_semantic_fusion.py", "--run", run, "--output", crops,
               "--model", run / "models/qwen3-embedding-0.6b")
        visual_scores = run / "qwen-visual-v2/scores.npz"
        wait_for_file(visual_scores, "vss-fusion-qwen-visual-20261119")
        visual_8b_scores = run / "qwen-visual-8b/scores.npz"
        wait_for_file(visual_8b_scores, "vss-fusion-qwen-visual-8b-20261119")
        for planner in (False, True):
            gate = run / ("learn-fusion-multimodal-plan" if planner else "learn-fusion-multimodal")
            invoke("learn_retrieval_fusion.py", "--run", run, "--input", visual_scores,
                   visual_8b_scores, crops / "scores.npz", "--out", gate,
                   *(["--planner"] if planner else []))
        gate = max((run / "learn-fusion-multimodal", run / "learn-fusion-multimodal-plan"),
                   key=lambda path: json.loads((path / "report.json").read_text())["selected"]["validation_map"])
        invoke("run_fresh_fusion.py", "--run", run, "--gate", gate, "--out", run / "fresh-fusion-multimodal.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--clips", type=Path, required=True)
    parser.add_argument("--stage", choices=["video", "combined"], required=True)
    main(parser.parse_args())
