# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""The pinned frame path must keep scope, coverage and evidence."""

from datetime import UTC
from datetime import datetime
import hashlib
import json
from unittest.mock import AsyncMock

import numpy as np
import pytest

from vss_core.search_core.clients.elastic import ElasticClient
from vss_core.search_core.clients.elastic import frame_index_revision
from vss_core.search_core.primitives import _attribute_helpers as helpers
from vss_core.search_core.primitives._frame_cache import PinnedFrameCache

BOUNDS = ("2025-01-01T00:00:00Z", "2025-01-02T00:00:00Z")
INDEX = "frame-test"
PIN = {"uuid": "test", "seq_no": 2}
KEYS = [("sensor-a", "person"), ("sensor-b", "person")]


@pytest.fixture
def cache(tmp_path):
    np.asarray([[1, 0], [0, 1], [-1, 0], [0, -1]], dtype="<f4").tofile(tmp_path / "frames.f32")
    (tmp_path / "frames.jsonl").write_text(
        "".join(json.dumps([i, {"leftX": i}, str(i)]) + "\n" for i in range(4)),
    )
    (tmp_path / "tracks.json").write_text(json.dumps({"keys": KEYS, "rows": [0, 0, 1, 1]}))
    hashes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    (tmp_path / "manifest.json").write_text(
        json.dumps(
            {
                "bounds": BOUNDS,
                "index": INDEX,
                "revision": PIN,
                "rows": 4,
                "dimension": 2,
                "sha256": hashes,
            }
        )
    )
    return PinnedFrameCache(tmp_path)


@pytest.fixture
def es():
    elastic = ElasticClient(endpoint="http://localhost", client=None)
    elastic.frame_index_revision = AsyncMock(return_value=PIN)
    elastic.msearch = AsyncMock()
    return elastic


@pytest.mark.asyncio
async def test_exact_scope_object_isolation_and_best_evidence(cache, es):
    prepared = helpers._prepare_frame_query([1.0, 0.0])
    result = await cache.lookup(es, INDEX, BOUNDS, KEYS, prepared, 2)
    assert result[KEYS[0]] == (0, {"leftX": 0, "rightX": 0, "topY": 0, "bottomY": 0}, 0.75, "0")
    assert result[KEYS[1]][:1] == (3,)
    assert result[KEYS[1]][2] == 0.25
    assert es.frame_index_revision.await_count == 2
    es.msearch.assert_not_awaited()


@pytest.mark.parametrize(
    ("index", "bounds", "keys", "pool"),
    [
        ("other", BOUNDS, KEYS, 2),
        (INDEX, BOUNDS[::-1], KEYS, 2),
        (INDEX, BOUNDS, [("sensor-a", "unknown")], 2),
        (INDEX, BOUNDS, KEYS, 1),
    ],
)
@pytest.mark.asyncio
async def test_unsupported_scope_uses_live_path(cache, es, index, bounds, keys, pool):
    assert await cache.lookup(es, index, bounds, keys, helpers._prepare_frame_query([1.0, 0.0]), pool) is None
    es.frame_index_revision.assert_not_awaited()


def response(frame_id, scores):
    source = {"id": frame_id, "timestamp": str(frame_id), "objects": [{"id": "person", "bbox": {"leftX": frame_id}}]}
    return {"_shards": {"failed": 0}, "hits": {"hits": [{"_score": value, "_source": source} for value in scores]}}


@pytest.mark.asyncio
async def test_live_resolution_of_best_frame_tie(cache, es):
    es.msearch.return_value = {"responses": [response(1, [0.8535534, 0.8535534])]}
    prepared = helpers._prepare_frame_query([1.0, 1.0])
    result = await cache.lookup(es, INDEX, BOUNDS, [KEYS[0]], prepared, 2)
    assert result[KEYS[0]][0] == 1
    es.msearch.assert_awaited_once()


@pytest.mark.parametrize("revisions", [[None], [PIN, {"uuid": "test", "seq_no": 3}]])
@pytest.mark.asyncio
async def test_revision_change_falls_back_through_live_frame_entrypoint(cache, es, revisions):
    es.frame_index_revision.side_effect = revisions
    live = response(9, [0.8, 0.6])
    es.msearch.return_value = {"responses": [live]}
    candidates = [{"_source": {"sensor": {"id": "sensor-a"}, "object": {"id": "person"}}}]
    with helpers.frame_query_scope(cache=cache):
        result = await helpers._perform_frame_lookups(
            candidates, [1.0, 0.0], INDEX, *(datetime.fromisoformat(value).astimezone(UTC) for value in BOUNDS), es, 2
        )
    assert result == [helpers._parse_frame_lookup(live, "person", 2)]
    es.msearch.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_tie_verification_does_not_return_cached_evidence(cache, es):
    es.msearch.return_value = {"responses": [{"timed_out": True}]}
    prepared = helpers._prepare_frame_query([1.0, 1.0])
    assert await cache.lookup(es, INDEX, BOUNDS, [KEYS[0]], prepared, 2) is None


def test_incomplete_or_uncommitted_index_cannot_be_pinned():
    shard = {
        "routing": {"state": "STARTED", "primary": True, "node": "node", "relocating_node": None},
        "commit": {"user_data": {"max_seq_no": "2", "history_uuid": "history"}},
        "seq_no": {"max_seq_no": 2, "local_checkpoint": 2},
        "docs": {"count": 10, "deleted": 0},
        "refresh": {"external_total": 12},
    }
    stats = {
        "_shards": {"failed": 0, "successful": 1},
        "indices": {
            INDEX: {
                "uuid": "index",
                "shards": {"0": [shard]},
            }
        },
    }
    assert frame_index_revision(stats, INDEX)["seq_no"] == 2
    shard["seq_no"]["max_seq_no"] = 3
    assert frame_index_revision(stats, INDEX) is None
    stats["_shards"]["failed"] = 1
    assert frame_index_revision(stats, INDEX) is None


@pytest.mark.asyncio
async def test_close_pooled_scores_fetch_scores_without_replacing_evidence(cache, es):
    # With similar, distinct normalized source scores, both pooled scores need
    # live rank verification but each winning frame is unambiguous.
    cache.vectors = np.asarray([[1, 0], [0, 1], [1, 0], [0, -1]], dtype=np.float32)
    es.msearch.return_value = {
        "responses": [{"_shards": {"failed": 0}, "hits": {"hits": [{"_score": 1.0}, {"_score": 0.5}]}}] * 2
    }
    result = await cache.lookup(es, INDEX, BOUNDS, KEYS, helpers._prepare_frame_query([1.0, 0.0]), 2)
    assert result[KEYS[0]][0] == 0 and result[KEYS[1]][0] == 2
    assert all(body["_source"] is False for body in es.msearch.await_args.kwargs["searches"][1::2])


@pytest.mark.asyncio
async def test_multiple_attributes_use_live_frame_path(cache, es):
    from vss_core.search_core.models.attribute_search import AttributeSearchInput
    from vss_core.search_core.primitives.attribute_search import AttributeSearch

    search = AttributeSearch(
        es=es, embed=AsyncMock(), behavior_index="behavior", behavior_index_wildcard="behavior-*", frames_index=INDEX
    )
    search._frame_cache = cache

    async def scoped(_):
        return helpers._pinned_frames.get()

    search._run_scoped = scoped
    assert await search.run(AttributeSearchInput(query="one")) is cache
    assert await search.run(AttributeSearchInput(query=["one", "two"])) is None
