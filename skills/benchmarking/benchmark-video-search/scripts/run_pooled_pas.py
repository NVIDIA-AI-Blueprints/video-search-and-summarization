# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Measure the frozen pooled SigLIP2 recipe on the matched native PAS gallery."""

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack, closing
from contextvars import ContextVar
import csv
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import time
from unittest.mock import patch

import httpx
import numpy as np

from flows.pooled_clip_fusion import blend_query_embeddings
from flows.shared_pools import Request, active, install
from vss_core.search_core.primitives import _attribute_helpers as ah
from vss_cli import config
from vss_cli.search.group import _runtime_from
from vss_core.search_core.clients.elastic import ElasticClient, frame_index_revision
from vss_core.search_core.clients.rtvi_cv_embed import RTVICVEmbedClient
from vss_core.search_core.host import VSSSearch


ROW = "forced-native-attribute-pooled14"
PRIOR = "20261122-0646-native-pooled-routing"
REFERENCE = "20261123-0519-native-siglip-parity"
QUALIFICATION = "20261123-1424-native-pas-followup/qualification40-retry"


def read(path):
    return json.loads(path.read_text())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2) + "\n")
    tmp.replace(path)


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return response.json()


def load_frozen_gallery(receipt_path):
    receipt = read(receipt_path)
    assert receipt["container"] == "pas-age1-es-1424"
    gallery = Path(receipt["scorer_gallery"])
    assert gallery.parent.resolve() == receipt_path.parent.resolve()
    assert digest(gallery) == receipt["sha256"][gallery.name]
    source = read(gallery)
    assert source["scope"] == ROW and source["benchmark_query_count"] == 2316
    endpoint = receipt["direct_on_host_bridge"]
    raw, behavior = receipt["raw_index"], receipt["behavior_index"]
    with httpx.Client(base_url=endpoint, timeout=30) as client:
        for kind, index in (("raw", raw), ("behavior", behavior)):
            settings = request(client, "GET", f"/{index}/_settings", params={"flat_settings": "true"})
            actual = settings[index]["settings"]
            assert actual["index.blocks.write"] == "true"
            assert actual["index.uuid"] == receipt["indices"][kind]["uuid"]
    return {"endpoint": endpoint, "raw_index": raw, "behavior_index": behavior,
            "clips": [{"sensor_id": r["index_source"], "clip_id": r["clip_id"]} for r in source["clips"]]}


def revision(client, index):
    result = request(client, "GET", f"/{index}/_stats/docs,refresh", params={"level": "shards"})
    return frame_index_revision(result, index)


async def capture(args, spec, out, sensor_to_clip, scopes):
    prior = args.runs_root / PRIOR
    reference = args.runs_root / REFERENCE
    endpoint = spec["endpoint"]
    indices = spec["raw_index"], spec["behavior_index"]
    bounds = [scopes["bounds"][k] for k in ("timestamp_start", "timestamp_end")]
    rows = read(prior / f"{ROW}-queries.json")
    random.Random(read(prior / "run-config.json")["shuffle_seed"]).shuffle(rows)
    assert len(rows) == len({row["query_id"] for row in rows}) == 2316
    if args.samples:
        rows = rows[:args.samples]
    mean = np.load(reference / "gallery-mean.npy")
    with httpx.Client(base_url=endpoint, timeout=120) as client:
        pins = {name: revision(client, name) for name in indices}
        assert all(pins.values()), "The isolated indexes must be stable before qualification"
        run_pin = {
            "gallery_manifest_sha256": digest(args.gallery),
            "query_sha256": digest(prior / f"{ROW}-queries.json"),
            "labels_sha256": digest(prior / "scoring-labels.json"),
            "driver_sha256": digest(Path(__file__)),
            "sdk_head": args.sdk_commit,
            "scoring": "equal original/photo SigLIP2, fixed center, 75/25 top-40 and top-5",
            "mean_sha256": digest(reference / "gallery-mean.npy"), "revisions": pins,
            "bounds": bounds, "pool": 40, "offset": -0.08, "queries": len(rows),
            "concurrency": args.concurrency, "vst_enrichment": False,
        }
        protocol = out / "protocol.json"
        if protocol.exists():
            assert read(protocol) == run_pin
            cache = args.runs_root / QUALIFICATION / "cache"
        else:
            out.mkdir(exist_ok=True)
            archived = args.runs_root / QUALIFICATION
            frozen = read(archived / "protocol.json")
            assert pins == frozen["revisions"] and bounds == frozen["bounds"]
            assert run_pin["gallery_manifest_sha256"] == frozen["gallery_manifest_sha256"]
            cache = archived / "cache"
            write(out / "gallery-audit.json", read(archived / "gallery-audit.json"))
            write(protocol, run_pin)
        audit = read(out / "gallery-audit.json")
        print(json.dumps(audit), flush=True)

        # This isolated benchmark has no VST registrations for its replayed sensors.
        runtime = replace(_runtime_from(config.load()), es_endpoint=endpoint, behavior_es_endpoint=endpoint,
                          frames_index=indices[0], behavior_index=indices[1], enable_frame_lookup=True,
                          attribute_frame_query_offset=tuple(-0.08 * float(v) for v in mean),
                          attribute_frame_cache_dir=str(cache),
                          attribute_representative_weight=0.0, merge_adjacent=False,
                          vst_internal_url=None, vst_external_url=None)
        embedding_context = ContextVar("pas_request_embedding")
        original_prepare = ah._prepare_frame_query

        async def scoped_embedding(self, text):
            embedding, _ = embedding_context.get()
            return embedding

        def prepare_frame_query(embedding):
            _, offset = embedding_context.get()
            token = ah._frame_query_offset.set(offset)
            try:
                return original_prepare(embedding)
            finally:
                ah._frame_query_offset.reset(token)
        original_scan = ElasticClient.exhaustive_vector_search

        async def exact_sources(self, **kwargs):
            assert kwargs["index"] == indices[1]
            for i, clause in enumerate(kwargs["filters"]):
                should = clause.get("bool", {}).get("should", ())
                names = {c["term"]["sensor.id.keyword"] for c in should
                         if "sensor.id.keyword" in c.get("term", {})}
                terms = set(clause.get("terms", {}).get("sensor.id.keyword", ()))
                if names or terms:
                    assert names | terms == sensor_to_clip.keys()
                    kwargs["filters"][i] = {"terms": {"sensor.id.keyword": sorted(sensor_to_clip)}}
                    break
            else:
                raise RuntimeError("Missing exact PAS source scope")
            result = await original_scan(self, **kwargs)
            coverage = result["candidate_coverage"]
            assert coverage["exhaustive"] and coverage["indexed"] == audit["behavior_docs"]
            return result

        with ExitStack() as hooks:
            hooks.enter_context(patch.object(RTVICVEmbedClient, "get_text_embedding", scoped_embedding))
            hooks.enter_context(patch.object(ah, "_prepare_frame_query", prepare_frame_query))
            hooks.enter_context(install(exact_sources, ElasticClient))
            async with VSSSearch.from_runtime(runtime, critic=None) as sdk:
                await search_queries(args, rows, scope=sensor_to_clip, out=out, sdk=sdk,
                                     endpoint=runtime.rtvi_cv_endpoint, client=client, pins=pins,
                                     bounds=scopes["bounds"], mean=mean, embedding_context=embedding_context)
        assert all(revision(client, name) == pin for name, pin in pins.items())


async def search_queries(args, rows, scope, out, sdk, endpoint, client, pins, bounds, mean, embedding_context):
    semaphore = asyncio.Semaphore(args.concurrency)
    encoder = RTVICVEmbedClient(endpoint)
    try:
        await capture_rows(rows, scope, out, sdk, encoder, client, pins, bounds, mean, embedding_context, semaphore)
    finally:
        await encoder.aclose()


async def capture_rows(rows, scope, out, sdk, encoder, client, pins, bounds, mean, embedding_context, semaphore):
    with closing(sqlite3.connect(out / "captures.sqlite")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS captures (query_id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        done = {key for key, in db.execute("SELECT query_id FROM captures")}
        assert done <= {row["query_id"] for row in rows}
        axis = [scope[sensor] for sensor in sorted(scope)]
        async def get(row):
            async with semaphore:
                qid, text = row["query_id"], row["query"]
                start = time.perf_counter()
                async with asyncio.TaskGroup() as jobs:
                    original = jobs.create_task(encoder._fetch_text_embedding(text))
                    photo = jobs.create_task(encoder._fetch_text_embedding("A photo of " + text))
                blended = blend_query_embeddings(original.result(), photo.result(), mean)
                request = Request(shared=True)
                pool_token = active.set(request)
                embed_token = embedding_context.set(blended)
                try:
                    result = await sdk.search(
                        search_mode="attribute", source_type="video_file", original_query=text,
                        attributes=[text], video_sources=list(scope), top_k=len(scope),
                        candidate_limit=100000, max_hits_per_source=1, frames_only=False,
                        attribute_frame_pool_size=40, **bounds,
                    )
                finally:
                    embedding_context.reset(embed_token)
                    active.reset(pool_token)
                assert not any(word in message.lower() for word in ("failed", "degraded", "unavailable")
                               for message in result.search_messages)
                assert request.counts["behavior_scans"] == 1
                assert request.pool5 is not None
                pool40 = {scope[hit.sensor_id_raw or hit.sensor_id]: hit.similarity for hit in result.data}
                pool5 = {scope[hit.sensor_id_raw or hit.sensor_id]: hit.similarity for hit in request.pool5}
                assert len(pool40) == len(pool5) == len(result.data) == len(request.pool5) == len(scope)
                mixed = {clip: 0.25 * (2 * pool5[clip] - 1) + 0.75 * (2 * pool40[clip] - 1) for clip in axis}
                ranking = sorted(mixed.items(), key=lambda item: -item[1])
                entry = {"ranking": ranking, "pool40": list(pool40.items()), "pool5": list(pool5.items()),
                         "elapsed_s": time.perf_counter() - start, "timings": result.timings.model_dump(),
                         "cache_hit": all(hit for _, hit in request.cache_hits)}
                db.execute("INSERT INTO captures VALUES (?, ?)", (qid, json.dumps(entry, allow_nan=False)))
                db.commit()
                done.add(qid)
                if len(done) <= 5 or len(done) % 100 == 0:
                    assert all(revision(client, name) == pin for name, pin in pins.items())
                    print(len(done), qid, len(ranking), round(entry["elapsed_s"], 3), flush=True)

        async with asyncio.TaskGroup() as group:
            for row in rows:
                if row["query_id"] not in done:
                    group.create_task(get(row))
        assert len(done) == len(rows)


def score(out, scope, prior, reference):
    labels = {q["query_id"]: set(q["relevant_clip_ids"])
              for q in read(prior / "scoring-labels.json")[ROW]}
    with (reference / "split.csv").open() as stream:
        splits = {row["query_id"]: row["split"] for row in csv.DictReader(stream)}
    aps, latency, missing, depths = {}, [], Counter(), Counter()
    cache_hits = 0
    captures = out / "captures.sqlite"
    with closing(sqlite3.connect(captures.as_uri() + "?mode=ro", uri=True)) as db:
        for key, payload in db.execute("SELECT query_id, payload FROM captures"):
            row = json.loads(payload)
            order = [clip for clip, score in row["ranking"]]
            depths[len(order)] += 1
            missing.update(scope.difference(order))
            ranks = [i for i, clip in enumerate(order, 1) if clip in labels[key]]
            aps[key] = 100 * sum(count / rank for count, rank in enumerate(ranks, 1)) / len(labels[key])
            latency.append(row["elapsed_s"])
            cache_hits += row["cache_hit"]
    assert len(aps) == read(out / "protocol.json")["queries"]
    by_split = {split: [ap for key, ap in aps.items() if splits[key] == split]
                for split in ("dev", "validation", "test")}
    report = {"queries": len(aps), "clip_mAP_percent": float(np.mean(list(aps.values()))),
              "split_mAP_percent": {k: float(np.mean(values)) for k, values in by_split.items() if values},
              "depths": depths, "unreturned_clip_counts": missing, "cache_hits": cache_hits,
              "mean_seconds": float(np.mean(latency)), "p95_seconds": float(np.percentile(latency, 95))}
    write(out / "per-query-ap.json", aps)
    write(out / "score.json", report)
    print(json.dumps(report, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-root", type=Path, required=True)
    parser.add_argument("gallery", type=Path)
    parser.add_argument("output", type=lambda path: Path(path).resolve())
    parser.add_argument("--samples", type=int, default=0)
    parser.add_argument("--concurrency", type=int, choices=(1, 2, 4, 6), default=1)
    parser.add_argument("--sdk-commit", help="Source SHA when running an exported checkout")
    args = parser.parse_args()
    if not 0 <= args.samples <= 2316:
        parser.error("--samples must be between 0 and 2316")
    prior = args.runs_root / PRIOR
    os.environ.setdefault("VSS_CONFIG_HOME", str(prior / "cli-config"))
    if args.sdk_commit is None:
        args.sdk_commit = subprocess.check_output(
            ["git", "-C", str(Path(__file__).resolve().parent), "rev-parse", "HEAD"], text=True
        ).strip()
    spec = load_frozen_gallery(args.gallery)
    scope = read(prior / "gallery-scope.json")
    sensor_to_clip = {r["sensor_id"]: r["clip_id"] for r in spec["clips"]}
    assert len(sensor_to_clip) == len(spec["clips"]) == 383
    assert set(sensor_to_clip.values()) == set(scope[ROW])
    asyncio.run(capture(args, spec, args.output, sensor_to_clip, scope))
    score(args.output, set(scope[ROW]), prior, args.runs_root / REFERENCE)


if __name__ == "__main__":
    main()
