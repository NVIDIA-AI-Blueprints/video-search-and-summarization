# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Bounded frame vectors for a fixed, revision-pinned raw-index scope."""

from __future__ import annotations

import asyncio
import hashlib
from itertools import pairwise
import json
import logging
from typing import TYPE_CHECKING
from typing import Any

import numpy as np

from ..clients.elastic import ElasticClient
from . import _attribute_helpers as ah

if TYPE_CHECKING:
    from pathlib import Path

logger = logging.getLogger(__name__)

_MAX_VECTOR_BYTES = 768 * 1024**2
_MAX_METADATA_BYTES = 64 * 1024**2
_MAX_ROWS = 200_000
_MAX_VERIFY_TRACKS = 384
# Local and Painless float reductions can round in different directions. Use
# the live script when that difference could affect evidence or a pooled rank.
_SCORE_GUARD = 5e-7
_DATA_FILES = ("frames.f32", "frames.jsonl", "tracks.json")

_Key = tuple[str, str]


class PinnedFrameCache:
    """Read-only scoring data owned by one SDK attribute-search instance."""

    def __init__(self, folder: Path) -> None:
        with (folder / "manifest.json").open("rb") as stream:
            manifest = json.loads(stream.read(8192))
        self.index = manifest["index"]
        self.bounds = tuple(manifest["bounds"])
        self.revision = manifest["revision"]
        if not isinstance(self.revision, dict) or not self.revision:
            raise ValueError("Frame cache has no index revision")
        rows, dimension = manifest["rows"], manifest["dimension"]
        if not (0 < rows <= _MAX_ROWS and 0 < dimension <= 2048):
            raise ValueError("Unsupported frame cache dimensions")
        vector_bytes = rows * dimension * 4
        if vector_bytes > _MAX_VECTOR_BYTES or (folder / "frames.f32").stat().st_size != vector_bytes:
            raise ValueError("Frame cache vector length does not match its bounded manifest")
        for name in _DATA_FILES:
            path = folder / name
            if name != "frames.f32" and path.stat().st_size > _MAX_METADATA_BYTES:
                raise ValueError("Frame cache metadata exceeds its size limit")
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != manifest["sha256"][name]:
                    raise ValueError("Frame cache checksum mismatch")

        tracks = json.loads((folder / "tracks.json").read_bytes())
        keys = [tuple(key) for key in tracks["keys"]]
        row_track = np.asarray(tracks["rows"], dtype=np.intp)
        if (
            not keys
            or len(keys) != len(set(keys))
            or row_track.shape != (rows,)
            or np.any(row_track < 0)
            or np.any(row_track >= len(keys))
        ):
            raise ValueError("Frame cache track axis does not match its manifest")
        order = np.argsort(row_track, kind="stable")
        counts = np.bincount(row_track, minlength=len(keys))
        if np.any(counts == 0):
            raise ValueError("Frame cache has a track without indexed frames")
        ends = np.cumsum(counts)
        self.tracks = dict(zip(keys, np.split(order, ends[:-1]), strict=True))
        with (folder / "frames.jsonl").open("rb") as stream:
            self.evidence = [json.loads(line) for line in stream]
        if len(self.evidence) != rows:
            raise ValueError("Frame cache evidence does not match its vector axis")
        vectors = np.fromfile(folder / "frames.f32", dtype="<f4").reshape(rows, dimension)
        norms = np.sqrt(np.einsum("ij,ij->i", vectors, vectors))
        if not np.all(np.isfinite(norms) & (norms > 0)):
            raise ValueError("Frame cache requires finite nonzero indexed vectors")
        vectors /= norms[:, None]
        vectors.flags.writeable = False
        self.vectors = vectors

    def _score(
        self, keys: list[_Key], prepared: dict[str, Any], pool_size: int
    ) -> tuple[dict[_Key, ah.FrameLookupResult], set[_Key], set[_Key]]:
        query = np.asarray(prepared["query_vector"], dtype=np.float32) / prepared["query_norm"]
        dots = np.einsum("ij,j->i", self.vectors, query)
        scores = (np.clip(dots, -1, 1) + 1) * 0.5
        results = {}
        evidence_ties = set()
        for key in keys:
            indices = self.tracks[key]
            values = scores[indices]
            best = int(values.argmax())
            best_score = float(values[best])
            if np.count_nonzero(values >= best_score - _SCORE_GUARD) > 1:
                evidence_ties.add(key)
            count = min(pool_size, len(values))
            pooled = np.partition(values, -count)[-count:] if count < len(values) else values
            frame_id, bbox, stamp = self.evidence[indices[best]]
            results[key] = (frame_id, ah._frame_bbox(bbox), float(pooled.mean(dtype=np.float64)), stamp)

        verify = evidence_ties.copy()
        ranked = sorted(results, key=lambda key: results[key][2])
        for left, right in pairwise(ranked):
            if results[right][2] - results[left][2] <= _SCORE_GUARD:
                verify.update((left, right))
        return results, verify, evidence_ties

    async def lookup(
        self,
        es: Any,
        index: str | list[str],
        bounds: tuple[str, str],
        keys: list[_Key],
        prepared: dict[str, Any],
        pool_size: int,
    ) -> dict[_Key, ah.FrameLookupResult] | None:
        """Score a covered request, or let the caller use ordinary live lookups."""
        if (
            not isinstance(es, ElasticClient)
            or index != self.index
            or bounds != self.bounds
            or not 2 <= pool_size <= 64
            or len(prepared["query_vector"]) != self.vectors.shape[1]
            or not prepared["query_norm"]
            or any(key not in self.tracks for key in keys)
        ):
            return None
        try:
            if await es.frame_index_revision(index) != self.revision:
                return None
            results, verify, evidence_ties = await asyncio.to_thread(self._score, keys, prepared, pool_size)
            if len(verify) > _MAX_VERIFY_TRACKS:
                return None
            checks = [key for key in keys if key in verify]
            for offset in range(0, len(checks), ah.FRAME_MSEARCH_BATCH_SIZE):
                batch = checks[offset : offset + ah.FRAME_MSEARCH_BATCH_SIZE]
                searches = []
                for sensor, obj in batch:
                    body = ah._frame_lookup_body(
                        sensor, obj, *bounds, prepared["query_vector"], prepared=prepared, frame_pool_size=pool_size
                    )
                    if (sensor, obj) not in evidence_ties:
                        body["_source"] = False
                    searches.extend(({}, body))
                response = await es.msearch(
                    index=index, searches=searches, max_concurrent_searches=ah.FRAME_LOOKUP_CONCURRENCY
                )
                responses = response["responses"]
                for key, item in zip(batch, responses, strict=True):
                    if item.get("error") or item.get("timed_out") or item["_shards"]["failed"]:
                        return None
                    hits = item["hits"]["hits"]
                    if len(hits) != min(pool_size, len(self.tracks[key])):
                        return None
                    if key in evidence_ties:
                        exact = ah._parse_frame_lookup(item, key[1], pool_size)
                    else:
                        frame, bbox, _, timestamp = results[key]
                        exact = (frame, bbox, ah._pool_frame_scores(hits, pool_size), timestamp)
                    if exact[2] is None or abs(exact[2] - results[key][2]) > _SCORE_GUARD:
                        return None
                    results[key] = exact
            if await es.frame_index_revision(index) != self.revision:
                return None
            return results
        except Exception:
            logger.warning("Pinned frame cache verification failed; using live frame lookup", exc_info=True)
            return None
