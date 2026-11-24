# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Process-local top-5/top-40 adapter for the pinned attribute-only SDK path."""

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from itertools import pairwise
from unittest.mock import patch

import numpy as np

from vss_core.search_core.primitives import _attribute_helpers as ah, _frame_cache as fc
from vss_core.search_core.primitives._search_helpers import attribute_result_to_search_result

POOL_SIZES = (40, 5)


@dataclass
class Request:
    shared: bool
    counts: Counter = field(default_factory=Counter)
    cache_hits: list = field(default_factory=list)
    local_scores: dict = field(default_factory=dict)
    cache_inputs: tuple | None = None
    other_frames: dict = field(default_factory=dict)
    by_result: dict = field(default_factory=dict)
    pool5: list | None = None


active = ContextVar("shared_pool_request", default=None)


def score_both(cache, keys, prepared):
    """Use the cache's float32 cosine and float64 mean for both prefixes."""
    query = np.asarray(prepared["query_vector"], dtype=np.float32) / prepared["query_norm"]
    dots = np.einsum("ij,j->i", cache.vectors, query)
    scores = (np.clip(dots, -1, 1) + 1) * 0.5
    results = {size: {} for size in POOL_SIZES}
    evidence_ties = set()
    for key in keys:
        indices = cache.tracks[key]
        values = scores[indices]
        best = int(values.argmax())
        if np.count_nonzero(values >= float(values[best]) - fc._SCORE_GUARD) > 1:
            evidence_ties.add(key)
        frame_id, bbox, stamp = cache.evidence[indices[best]]
        bbox = ah._frame_bbox(bbox)
        strongest = values
        for size in POOL_SIZES:
            if size < len(strongest):
                strongest = np.partition(strongest, -size)[-size:]
            results[size][key] = (frame_id, bbox, float(strongest.mean(dtype=np.float64)), stamp)

    output = {}
    for size, items in results.items():
        verify = evidence_ties.copy()
        ranked = sorted(items, key=lambda key: items[key][2])
        for left, right in pairwise(ranked):
            if items[right][2] - items[left][2] <= fc._SCORE_GUARD:
                verify.update((left, right))
        output[size] = items, verify, evidence_ties
    return output


def select_pool5(results, request, top_k, map_hit):
    """Mirror native exact append and conversion for one unmerged hit per source."""
    rows = []
    for result in results:
        hit, frame40 = request.by_result[id(result)]
        frame5 = request.other_frames[id(hit)]
        frame_score = frame5[2] if frame5 is not None else None
        rank_key = ah._append_rank_key(result)
        score = -rank_key[0] if frame_score is None else frame_score
        rows.append(((-score, *rank_key), result, hit, frame40, frame5))

    selected = {}
    for _, result, hit, frame40, frame5 in sorted(rows, key=lambda row: row[0]):
        meta = result.metadata
        if meta.sensor_id in selected:
            continue
        if frame40 != frame5:
            if frame40 is None or frame5 is None or (frame40[:2], frame40[3]) != (frame5[:2], frame5[3]):
                # Size-dependent live evidence can differ even at equal scores.
                mapped = map_hit(hit, frame5)
                if mapped is None:
                    raise RuntimeError("Unprocessable alternate frame evidence")
                frame_fields = {name: getattr(mapped.metadata, name) for name in ("frame_timestamp", "bbox")}
                request.counts["alternate_evidence_remaps"] += 1
            else:
                frame_fields = {}
            meta = meta.model_copy(update={"frame_score": frame5[2] if frame5 else None, **frame_fields})
            result = result.model_copy(update={"metadata": meta})
        selected[meta.sensor_id] = attribute_result_to_search_result(result)
        if len(selected) == top_k:
            break
    # Conversion uses behavior similarity for a zero or absent frame score.
    return sorted(selected.values(), key=lambda result: result.similarity, reverse=True)


@contextmanager
def install(try_scan, es_class):
    """Instrument real native calls and enable sharing only in the active request."""
    native_score = fc.PinnedFrameCache._score
    native_lookup = fc.PinnedFrameCache.lookup
    native_frames = ah._perform_frame_lookups
    native_map = ah._safe_hit_to_result
    native_search = ah.search_by_attributes

    async def scan(self, **kwargs):
        request = active.get()
        if request is not None:
            request.counts["behavior_scans"] += 1
        result = await try_scan(self, **kwargs)
        if request is not None:
            request.counts["behavior_indexed"] += result["candidate_coverage"]["indexed"]
            request.counts["behavior_hits"] += len(result["hits"]["hits"])
        return result

    def score(self, keys, prepared, size):
        request = active.get()
        if request is None or not request.shared:
            if request is not None:
                request.counts["frame_vector_passes"] += 1
                request.counts["frame_vectors_scored"] += len(self.vectors)
            return native_score(self, keys, prepared, size)
        if not request.local_scores:
            request.counts["frame_vector_passes"] += 1
            request.counts["frame_vectors_scored"] += len(self.vectors)
            request.counts["tracks_scored"] += len(keys)
            request.cache_inputs = (self, keys, prepared)
            request.local_scores = score_both(self, keys, prepared)
        if request.cache_inputs != (self, keys, prepared):
            raise RuntimeError("Shared frame pools received different inputs")
        request.counts[f"pool{size}_uses_shared_scores"] += 1
        return request.local_scores.pop(size)

    async def lookup(self, es, index, bounds, keys, prepared, size):
        result = await native_lookup(self, es, index, bounds, keys, prepared, size)
        request = active.get()
        if request is not None:
            request.cache_hits.append([size, result is not None])
        return result

    async def frames(**kwargs):
        request = active.get()
        primary = await native_frames(**kwargs)
        if request is not None and request.shared:
            if kwargs["frame_pool_size"] != 40:
                raise RuntimeError("Shared attribute call must request top-40")
            alternate = await native_frames(**{**kwargs, "frame_pool_size": 5})
            request.other_frames = {
                id(hit): frame for hit, frame in zip(kwargs["candidates"], alternate, strict=True)
            }
        return primary

    def map_candidate(hit, frame):
        result = native_map(hit, frame)
        request = active.get()
        if request is not None:
            request.counts["candidate_metadata_rows"] += 1
            if request.shared and result is not None:
                request.by_result[id(result)] = (hit, frame)
        return result

    async def search_candidates(**kwargs):
        results = await native_search(**kwargs)
        request = active.get()
        if request is not None and request.shared:
            if not kwargs["complete_pool"] or kwargs["exclude_videos"] or kwargs["representative_weight"]:
                raise RuntimeError("Unexpected shared-pool search configuration")
            request.pool5 = select_pool5(results, request, kwargs["top_k"], native_map)
        return results

    with (
        patch.object(es_class, "exhaustive_vector_search", scan),
        patch.object(fc.PinnedFrameCache, "_score", score),
        patch.object(fc.PinnedFrameCache, "lookup", lookup),
        patch.object(ah, "_perform_frame_lookups", frames),
        patch.object(ah, "_safe_hit_to_result", map_candidate),
        patch.object(ah, "search_by_attributes", search_candidates),
    ):
        yield
