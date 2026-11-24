# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Focused parity and native guard/fallback tests for the shared adapter."""

from datetime import datetime
import unittest
from unittest.mock import AsyncMock

import numpy as np


from flows.shared_pools import POOL_SIZES, Request, active, ah, fc, install, score_both, select_pool5

BOUNDS = ("2025-01-01T00:00:00Z", "2025-01-01T00:00:06Z")
INDEX = "frame-test"
PIN = {"uuid": "frame-test", "seq_no": 2}
STALE = {**PIN, "seq_no": 3}
KEY = ("sensor", "person")
VECTOR = [1.0, 0.0]


def cache_for(groups):
    cache = object.__new__(fc.PinnedFrameCache)
    cache.index, cache.bounds, cache.revision = INDEX, BOUNDS, PIN
    offsets = np.cumsum([0, *(len(group) for group in groups)])
    cache.tracks = {(KEY[0], KEY[1] if i == 0 else str(i)): np.arange(left, right)
                    for i, (left, right) in enumerate(zip(offsets[:-1], offsets[1:], strict=True))}
    angles = np.concatenate(groups)
    cache.vectors = np.column_stack((np.cos(angles), np.sin(angles))).astype(np.float32)
    cache.evidence = [(str(i), {"leftX": i}, str(i)) for i in range(len(angles))]
    return cache


def live_response(frame_id, score):
    source = {"id": frame_id, "timestamp": frame_id,
              "objects": [{"id": KEY[1], "bbox": {"leftX": 0}}]}
    return {"_shards": {"failed": 0}, "hits": {"hits": [{"_score": score, "_source": source}]}}


class SharedPoolsTests(unittest.IsolatedAsyncioTestCase):
    def test_small_equal_and_large_pool_sizes_match_native(self):
        rng = np.random.default_rng(42)
        sizes = (1, 4, 5, 6, 39, 40, 41, 65)
        cache = cache_for([rng.uniform(0, np.pi, size) for size in sizes])
        keys = list(cache.tracks)
        prepared = ah._prepare_frame_query(VECTOR)
        actual = score_both(cache, keys, prepared)
        for size in POOL_SIZES:
            self.assertEqual(actual[size], cache._score(keys, prepared, size))
        for key, count in zip(keys, sizes, strict=True):
            if count <= 5:
                self.assertEqual(actual[5][0][key], actual[40][0][key])

    def test_close_score_guard_is_independent_of_pool_size(self):
        shifted = np.array([[1, 0.875, 0.75, 0.625, 0.5, 0.25],
                            [1, 0.875, 0.75, 0.625, 0.4375, 0.3125]])
        cache = cache_for(np.arccos(2 * shifted - 1))
        keys = list(cache.tracks)
        output = score_both(cache, keys, ah._prepare_frame_query(VECTOR))
        self.assertEqual(output[40][1], set(keys))
        self.assertEqual(output[5][1], set())
        self.assertEqual(output[40][2], set())

    def test_pool5_selects_independent_best_and_preserves_conversion_order(self):
        pairs = [
            ("a", "wins-40", 0.8, 0.8, 0.82),
            ("a", "wins-5", 0.7, 0.7, 0.95),
            ("b", "lower-behavior", 0.3, 0.5, 0.9),
            ("b", "same-score-z", 0.4, 0.5, 0.9),
            ("b", "same-score-a", 0.4, 0.5, 0.9),
            ("c", "zero-frame", 0.99, 0.0, 0.0),
            ("d", "no-frame", 0.92, None, None),
        ]
        request, results = Request(True), []
        for sensor, obj, behavior, p40, p5 in pairs:
            hit = {"_score": behavior, "_source": {"sensor": {"id": sensor}, "object": {"id": obj}}}
            f40 = ("f40", {}, p40, "40") if p40 is not None else None
            f5 = ("f5", {"leftX": 1}, p5, "5") if p5 is not None else None
            result = ah.hit_to_result(hit, f40)
            results.append(result)
            request.by_result[id(result)] = hit, f40
            request.other_frames[id(hit)] = f5
        selected = select_pool5(results, request, 4, ah.hit_to_result)
        self.assertEqual([(r.sensor_id, r.object_ids[0], r.similarity) for r in selected],
                         [("c", "zero-frame", 0.99), ("a", "wins-5", 0.95),
                          ("d", "no-frame", 0.92), ("b", "same-score-a", 0.9)])
        self.assertIn("at 5", selected[1].description)
        self.assertEqual([r.sensor_id for r in select_pool5(results, request, 3, ah.hit_to_result)],
                         ["a", "d", "b"])

    async def run_lookups(self, cache, revisions, responses):
        es = fc.ElasticClient(endpoint="http://localhost", client=None)
        es.frame_index_revision = AsyncMock(side_effect=revisions)
        es.msearch = AsyncMock(side_effect=[{"responses": [item]} for item in responses])
        request = Request(True)
        hit = {"_source": {"sensor": {"id": KEY[0]}, "object": {"id": KEY[1]}}}
        start, end = map(datetime.fromisoformat, BOUNDS)
        token = active.set(request)
        try:
            with install(AsyncMock(), fc.ElasticClient), ah.frame_query_scope(cache=cache):
                primary, duplicate = await ah._perform_frame_lookups(
                    candidates=[hit, hit], query_embedding=VECTOR, frames_index=INDEX,
                    timestamp_start=start, timestamp_end=end, es=es, frame_pool_size=40
                )
                self.assertEqual(primary, duplicate)
        finally:
            active.reset(token)
        sizes = [call.kwargs["searches"][1]["size"] for call in es.msearch.await_args_list]
        return primary, request.other_frames[id(hit)], request, sizes

    async def test_both_cache_guards_resolve_ties_at_the_requested_size(self):
        cache = cache_for([[0.0, 0.0]])
        f40, f5, request, sizes = await self.run_lookups(
            cache, [PIN] * 4,
            [dict(item, hits={"hits": item["hits"]["hits"] * 2})
             for item in [live_response("forty-evidence", 1.0), live_response("five-evidence", 1.0)]],
        )
        self.assertEqual([f40[0], f5[0]], ["forty-evidence", "five-evidence"])
        self.assertEqual(request.counts["frame_vector_passes"], 1)
        self.assertEqual(request.cache_hits, [[40, True], [5, True]])
        self.assertEqual(sizes, [40, 5])

    async def test_stale_before_or_after_scoring_falls_back_at_both_sizes(self):
        cache = cache_for([[0.0, 1.0]])
        for revisions, passes in [([STALE, STALE], 0), ([PIN, STALE, STALE], 1)]:
            with self.subTest(revisions=revisions):
                f40, f5, request, sizes = await self.run_lookups(
                    cache, revisions, [live_response("live40", 0.71), live_response("live5", 0.81)]
                )
                self.assertEqual((f40[0], f40[2], f5[0], f5[2]), ("live40", 0.71, "live5", 0.81))
                self.assertEqual(request.counts["frame_vector_passes"], passes)
                self.assertEqual(request.cache_hits, [[40, False], [5, False]])
                self.assertEqual(sizes, [40, 5])

    async def test_failed_tie_guard_uses_native_live_fallback(self):
        cache = cache_for([[0.0, 0.0]])
        tie = live_response("verified5", 1.0)
        tie["hits"]["hits"] *= 2
        f40, f5, request, sizes = await self.run_lookups(
            cache, [PIN] * 3, [{"timed_out": True}, live_response("live40", 0.71), tie]
        )
        self.assertEqual([f40[0], f5[0]], ["live40", "verified5"])
        self.assertEqual(request.counts["frame_vector_passes"], 1)
        self.assertEqual(request.cache_hits, [[40, False], [5, True]])
        self.assertEqual(sizes, [40, 40, 5])


if __name__ == "__main__":
    unittest.main(verbosity=2)
