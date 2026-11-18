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
    elif args.stage == "regions":
        wait_for_file(run / "qwen-visual-v2/report.json", "vss-fusion-qwen-visual-20261119")
        inputs = [run / "qwen-visual-v2/scores.npz", run / "color-region-scores-v2.npz"]
        gate = run / "learn-fusion-color-regions"
        invoke("learn_retrieval_fusion.py", "--run", run, "--input", *inputs, "--out", gate, "--planner")
        invoke("run_fresh_fusion.py", "--run", run, "--gate", gate, "--out", run / "fresh-fusion-color-regions.json")
    elif args.stage == "mixed":
        wait_for_file(run / "qwen-visual-mixed-2b/report.json", "vss-fusion-qwen-visual-mixed-20261119")
        gate = run / "learn-fusion-captioned-video"
        sources = [run / part / "scores.npz" for part in ("qwen-visual-v2", "qwen-visual-mixed-2b")]
        invoke("learn_retrieval_fusion.py", "--run", run, "--input", *sources, "--out", gate, "--planner")
        invoke("run_fresh_fusion.py", "--run", run, "--gate", gate, "--out", run / "fresh-fusion-captioned-video.json")
    elif args.stage == "qualify":
        wait_for_file(run / "fresh-fusion-full-text.json", "vss-fusion-fresh-full-text-20261119")
        wait_for_file(run / "fresh-fusion-multimodal.json", "vss-fusion-extend-combined-20261119")
        wait_for_file(run / "fresh-fusion-captioned-video.json", "vss-fusion-extend-mixed-20261119")
        wait_for_file(run / "fresh-fusion-color-regions.json", "vss-fusion-extend-regions-20261119")
        probes = {
            "learn-fusion-text": "fresh-fusion-text.json",
            "learn-fusion-plan": "fresh-fusion-plan.json",
            "learn-fusion-video-v2": "fresh-fusion-video-v2.json",
            "learn-fusion-color-regions": "fresh-fusion-color-regions.json",
            "learn-fusion-captioned-video": "fresh-fusion-captioned-video.json",
            "learn-fusion-8b": "fresh-fusion-8b.json",
        }
        mixed = max(("learn-fusion-multimodal", "learn-fusion-multimodal-plan"),
                    key=lambda name: json.loads((run / name / "report.json").read_text())["selected"]["validation_map"])
        probes[mixed] = "fresh-fusion-multimodal.json"
        candidates = []
        for name, probe in probes.items():
            path = run / probe
            if not path.exists():
                continue
            timing = json.loads(path.read_text())
            metrics = json.loads((run / name / "report.json").read_text())
            if timing["queries"] == 100 and timing["mean_s"] < 1:
                candidates.append((metrics["selected"]["validation_map"], name, timing["mean_s"]))
        if not candidates:
            raise RuntimeError("No fusion configuration passed the latency probe")
        selected = max(candidates)
        (run / "fusion-qualification-selection.json").write_text(
            json.dumps({"selected": selected, "eligible": candidates,
                        "selection_fields": ["validation_mAP", "gate", "mean_probe_s"]}, indent=2)
        )
        if selected[1] != "learn-fusion-text":
            result = run / "fresh-fusion-full-selected.json"
            invoke("run_fresh_fusion.py", "--run", run, "--gate", run / selected[1],
                   "--out", result, "--full")
            invoke("audit_fresh_fusion.py", "--report", result, "--truth",
                   run / "offline-legs/matrices.npz", "--out", run / "fresh-fusion-full-audit.json")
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
    parser.add_argument("--stage", choices=["video", "regions", "combined", "mixed", "qualify"], required=True)
    main(parser.parse_args())
