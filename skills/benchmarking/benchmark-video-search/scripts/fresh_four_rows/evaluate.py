# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Qualify and run the four fresh evaluation rows."""

import argparse
import asyncio
import fcntl
import hashlib
import json
import random
import sqlite3
import sys
from pathlib import Path

import httpx

from .backend import ROWS, GalleryVectors, WarmSearch
from .gallery import CLIPS, digest, read, signature

SMOKE = (
    ("attribute", "A person wearing a violet scarf and yellow boots"),
    ("embed", "A bus turning at an intersection"),
    ("embed", "A person playing a violin"),
)
EXPECTED = 6040


def atomic(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def query_rows(path):
    rows = read(path)
    if len(rows) != EXPECTED:
        raise ValueError(f"Expected {EXPECTED} queries")
    if len({q["query_id"] for q in rows}) != EXPECTED:
        raise ValueError("Duplicate query IDs")
    for q in rows:
        if set(q) != {"query_id", "query"} or not all(
            isinstance(v, str) and v.strip() for v in q.values()
        ):
            raise ValueError("Inference input must consist of query_id and query only")
    return rows


def pin_for(args, cfg, runtime):
    here = Path(__file__).resolve().parent
    return {
        "config": cfg,
        "runtime": {
            k: getattr(runtime, k)
            for k in (
                "es_endpoint",
                "cosmos_embed_endpoint",
                "cosmos_embed_model",
                "rtvi_cv_endpoint",
                "frames_index",
                "video_embed_index",
                "merge_adjacent",
            )
        },
        "gallery_sha256": digest(args.gallery / "gallery.json"),
        "queries_sha256": digest(args.queries),
        "harness": {
            p.name: digest(p)
            for p in sorted(here.iterdir())
            if p.suffix in (".py", ".json", ".txt")
        },
        "sdk": {
            str(p.relative_to(args.sdk_repo)): digest(p)
            for root in (
                "libs/vss/core/src/vss_core/search_core",
                "libs/vss/cli/src/vss_cli",
            )
            for p in sorted((args.sdk_repo / root).rglob("*.py"))
        },
    }


def validate_result(data, row, gallery):
    ranking = data["ranking"]
    indexes = [item[0] for item in ranking]
    expected = (
        CLIPS
        if row == "faithful-routed90"
        else gallery["legs"]["videos" if data["route"] == "embed" else "frames"][
            "covered_clips"
        ]
    )
    # Native SDK embed ranks windows and can return fewer unique clips.
    # Native frames are time-filtered and may likewise have fewer indexed hits.
    if (
        not indexes
        or len(set(indexes)) != len(indexes)
        or not all(0 <= i < CLIPS for i in indexes)
    ):
        raise RuntimeError("Invalid ranking axis or empty ranking")
    if row == "faithful-routed90" and len(indexes) != expected:
        raise RuntimeError("Fusion did not rank the entire gallery")


async def warm(search, row, manifest):
    evidence = []
    for expected, query in SMOKE:
        result = await search.search(row, query)
        validate_result(result, row, manifest)
        if (
            row in ("faithful-routed90", "person-state-photo")
            and result["route"] != expected
        ):
            raise RuntimeError(
                f"Qualification {row}: expected {expected}, got {result['route']}"
            )
        evidence.append(
            {
                "route": result["route"],
                "depth": len(result["ranking"]),
                "backend": result["backend"],
                "elapsed_s": result["elapsed_s"],
            }
        )
    return evidence


async def capture(search, row, out, rows, manifest, pin_hash, audit):
    folder = out / row
    folder.mkdir(exist_ok=True)
    with (folder / "row.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        from contextlib import closing

        with closing(sqlite3.connect(folder / "captures.sqlite")) as db, db:
            db.execute("PRAGMA synchronous=FULL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK (id=1), pin TEXT)"
            )
            db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (pin_hash,))
            if (
                db.execute("SELECT pin FROM identity WHERE id=1").fetchone()[0]
                != pin_hash
            ):
                raise ValueError(f"Checkpoint identity differs for {row}")
            db.execute(
                "CREATE TABLE IF NOT EXISTS captures (query_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
            )
            db.commit()
            complete = {key for (key,) in db.execute("SELECT query_id FROM captures")}
            if complete - {q["query_id"] for q in rows}:
                raise ValueError("Checkpoint contains unknown queries")
            audit()
            if len(complete) < len(rows):
                await warm(search, row, manifest)
            for item in rows:
                qid = item["query_id"]
                if qid in complete:
                    continue
                for attempt in range(1, 4):
                    try:
                        record = await search.search(row, item["query"])
                        validate_result(record, row, manifest)
                        break
                    except Exception as exc:
                        atomic(
                            folder / "last-error.json",
                            {"query_id": qid, "attempt": attempt, "error": repr(exc)},
                        )
                        if attempt == 3:
                            raise
                        await asyncio.sleep(2**attempt)
                record["attempts"] = attempt
                db.execute(
                    "INSERT INTO captures VALUES (?, ?)",
                    (qid, json.dumps(record, allow_nan=False)),
                )
                db.commit()
                complete.add(qid)
                if len(complete) % 100 == 0:
                    audit()
                    print(row, len(complete), "/", len(rows), flush=True)
            audit()
            atomic(
                folder / "complete.json",
                {
                    "queries": len(complete),
                    "pin": pin_hash,
                    "gallery": manifest["signature"],
                },
            )


async def main(args):
    args.out.mkdir(parents=True, exist_ok=True)
    cfg = read(args.config)
    rows = query_rows(args.queries)
    random.Random(cfg["shuffle_seed"]).shuffle(rows)
    manifest = read(args.gallery / "gallery.json")
    if (
        len(set(manifest["sensor_axis"])) != CLIPS
        or len(set(manifest["clip_axis"])) != CLIPS
    ):
        raise ValueError("Invalid gallery axis")
    for component in ("core", "cli"):
        sys.path.insert(0, str(args.sdk_repo / "libs/vss" / component / "src"))
    from dataclasses import replace

    from vss_cli import config as cli_config
    from vss_cli.search.group import _runtime_from
    from vss_core.search_core.clients.cosmos_embed import CosmosEmbedClient
    from vss_core.search_core.clients.rtvi_cv_embed import RTVICVEmbedClient
    from vss_core.search_core.host import VSSSearch

    # Keep SDK HTTP sessions warm and bypass only its process-local query-vector LRU.
    for cls in (CosmosEmbedClient, RTVICVEmbedClient):
        cls.get_text_embedding = cls._fetch_text_embedding

    runtime = _runtime_from(
        cli_config.load(), {"fusion_method": "rrf", "merge_adjacent": False}
    )
    if not all(
        (
            runtime.es_endpoint,
            runtime.rtvi_cv_endpoint,
            runtime.cosmos_embed_endpoint,
            runtime.frames_index,
        )
    ):
        raise ValueError(
            "Fresh VSS CLI config must expose the Elasticsearch, RTVI-CV, RTVI-Embed and raw-frame resources"
        )
    runtime = replace(runtime, cosmos_embed_model=cfg["cosmos_model"])
    pin = pin_for(args, cfg, runtime)
    pin_hash = hashlib.sha256(json.dumps(pin, sort_keys=True).encode()).hexdigest()
    with httpx.Client(base_url=runtime.es_endpoint, timeout=120) as health:

        def audit():
            if signature(health) != manifest["signature"]:
                raise RuntimeError(
                    "Fresh live gallery generation changed or differs from the export"
                )

        audit()
        receipt = args.out / "qualification.json"
        if args.action == "run" and (
            not receipt.is_file() or read(receipt)["pin"] != pin_hash
        ):
            raise ValueError("Run qualify against this exact configuration first")
        selected = ROWS if args.row is None else (args.row,)
        vectors = (
            GalleryVectors(args.gallery, manifest, cfg["device"])
            if "faithful-routed90" in selected
            else None
        )
        async with (
            httpx.AsyncClient(timeout=180) as client,
            VSSSearch.from_runtime(runtime, critic=None) as sdk,
        ):
            search = WarmSearch(
                client, sdk, runtime, cfg, manifest["sensor_axis"], vectors
            )
            if args.action == "qualify":
                evidence = {row: await warm(search, row, manifest) for row in ROWS}
                audit()
                atomic(receipt, {"pin": pin_hash, "protocol": pin, "smoke": evidence})
            else:
                for row in selected:
                    await capture(
                        search, row, args.out, rows, manifest, pin_hash, audit
                    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("qualify", "run"))
    for arg in ("config", "queries", "gallery", "out", "sdk-repo"):
        parser.add_argument("--" + arg, type=Path, required=True)
    parser.add_argument("--row", choices=ROWS)
    args = parser.parse_args()
    if args.action == "qualify" and args.row:
        parser.error("Qualification covers all four rows")
    try:
        asyncio.run(main(args))
    except Exception:
        # A CLI dependency may replace the default exception hook.
        import traceback

        traceback.print_exc()
        raise SystemExit(1) from None
