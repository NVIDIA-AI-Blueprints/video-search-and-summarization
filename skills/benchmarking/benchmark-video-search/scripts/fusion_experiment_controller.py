# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Durable checkpointed controller for the isolated retrieval experiments."""
from __future__ import annotations
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import numpy as np

ROOT = Path(__file__).resolve().parent
UNITS = {"embeddings": "vss-fusion-embed-20261119", "photo": "vss-fusion-photo-20261119", "plans": "vss-fusion-plans-20261119", "semantic": "vss-fusion-semantic-20261119", "people": "vss-fusion-person-video-20261119"}


def count(db, table):
    if not db.exists():
        return 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(f"select count(*) from {table}").fetchone()[0]
    finally:
        con.close()


def main():
    queries = json.loads((ROOT / "queries.json").read_text())
    unique = len({q["query"] for q in queries})
    labels = np.load(ROOT / "offline-legs/matrices.npz")
    rng = np.random.default_rng(20261119)
    selected_ids = []
    for domain in ("pas", "event"):
        candidates = np.flatnonzero((labels["split"] == "test") & (labels["domains"] == domain))
        selected_ids.extend(rng.choice(candidates, 50, replace=False).tolist())
    rng.shuffle(selected_ids)
    warm = np.flatnonzero(labels["split"] == "dev")[:3].tolist()
    by_id = {q["query_id"]: q for q in queries}
    timing_queries = [by_id[str(labels["query_ids"][i])] for i in warm + selected_ids]
    # Sampling labels never enter the timing runner or search inference.
    (ROOT / "fresh-timing-queries.json").write_text(json.dumps(timing_queries))
    expected = {"embeddings": unique * 2, "photo": unique, "plans": len(queries), "semantic": 393, "people": len(json.loads((ROOT / "person-evidence/manifest.json").read_text())["people"])}
    databases = {"embeddings": ("query-embeddings.sqlite", "embeddings"), "photo": ("photo-embeddings.sqlite", "embeddings"), "plans": ("query-plans-v2.sqlite", "plans"), "semantic": ("semantic-gallery.sqlite", "captions"), "people": ("person-annotations-video.sqlite", "people")}
    previous = json.loads((ROOT / "experiment-status.json").read_text()) if (ROOT / "experiment-status.json").exists() else {}
    retries = {k: previous.get("collectors", {}).get(k, {}).get("checkpoint_restarts", 0) for k in UNITS}
    stages = {}
    while True:
        state = {k: count(ROOT / name, table) for k, (name, table) in databases.items()}
        ready = {k: state[k] == expected[k] for k in state}
        for key in state:
            if ready[key]:
                continue
            unit = UNITS[key]
            status = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True).stdout.strip()
            if status in ("failed", "inactive"):
                if retries[key] >= 2:
                    raise RuntimeError(f"Collector {key} failed after two checkpoint retries")
                subprocess.run(["systemctl", "restart", unit], check=True)
                retries[key] += 1
        for stage, available in (("vector-plain", ready["embeddings"]), ("vector-photo", ready["embeddings"] and ready["photo"]), ("atomic-photo", ready["embeddings"] and ready["photo"] and ready["plans"])):
            report = ROOT / stage / "report.json"
            if report.exists():
                stages[stage] = "complete"
                continue
            if not available:
                stages[stage] = "waiting"
                continue
            cmd = [sys.executable, str(ROOT / "experiment_vector_fusion.py"), "--gallery", str(ROOT / "gallery"), "--queries", str(ROOT / "queries.json"), "--matrices", str(ROOT / "offline-legs/matrices.npz"), "--embeddings", str(ROOT / "query-embeddings.sqlite"), "--output", str(ROOT / stage)]
            if "photo" in stage:
                cmd += ["--cv-leg", "cvphoto", "--photo-embeddings", str(ROOT / "photo-embeddings.sqlite")]
            if "atomic" in stage:
                cmd += ["--plans", str(ROOT / "query-plans-v2.sqlite")]
            with (ROOT / (stage + ".log")).open("a") as log:
                subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
            stages[stage] = "complete"
        status = {"time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "collectors": {k: {"completed": state[k], "expected": expected[k], "checkpoint_restarts": retries[k]} for k in state}, "stages": stages, "deployment_modified": False, "critic": False, "reranker": False}
        (ROOT / "experiment-status.tmp").write_text(json.dumps(status, indent=2))
        (ROOT / "experiment-status.tmp").replace(ROOT / "experiment-status.json")
        print(json.dumps(status), flush=True)
        if all(ready.values()) and all(x == "complete" for x in stages.values()):
            if not (ROOT / "latency-vector-best.json").exists():
                phase = max(stages, key=lambda stage: json.loads((ROOT / stage / "report.json").read_text())["selection"]["dev"])
                cmd = [sys.executable, str(ROOT / "measure_fusion_latency.py"), "--gallery", str(ROOT / "gallery"), "--queries", str(ROOT / "fresh-timing-queries.json"), "--report", str(ROOT / phase / "report.json"), "--output", str(ROOT / "latency-vector-best.json")]
                if "photo" in phase:
                    cmd.append("--photo")
                with (ROOT / "latency-vector-best.log").open("a") as log:
                    subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT, check=True)
            return
        time.sleep(30)


if __name__ == "__main__":
    main()
