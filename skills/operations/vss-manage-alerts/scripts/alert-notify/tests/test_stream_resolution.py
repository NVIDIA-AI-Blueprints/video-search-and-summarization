# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import sys
from pathlib import Path

import httpx

ALERT_NOTIFY_DIR = Path(__file__).resolve().parents[1]
if str(ALERT_NOTIFY_DIR) not in sys.path:
    sys.path.insert(0, str(ALERT_NOTIFY_DIR))

import server  # noqa: E402


class _FakeAsyncClient:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[str] = []

    async def get(self, url: str, **kwargs):
        self.calls.append(url)
        return self._handler(url)


def _json_response(url: str, status_code: int, payload) -> httpx.Response:
    req = httpx.Request("GET", url)
    return httpx.Response(status_code, json=payload, request=req)


def _reset_server_state(client, endpoint: str = "vst.local:30000") -> None:
    server._sensor_cache.clear()
    server._http_client = client
    server.VST_ENDPOINT = endpoint


def test_pick_stream_id_prefers_main_and_skips_invalid() -> None:
    streams = [
        {"streamId": None, "isMain": True},
        {"streamId": "   ", "isMain": True},
        {"streamId": 12345, "isMain": True},
        {"streamId": "sub-stream-1", "isMain": False},
        {"streamId": "main-stream-2", "isMain": True},
    ]
    assert server._pick_stream_id(streams) == "main-stream-2"

    no_main = [
        {"streamId": "", "isMain": False},
        {"streamId": "first-valid-stream", "isMain": False},
        {"streamId": "second-valid-stream", "isMain": False},
    ]
    assert server._pick_stream_id(no_main) == "first-valid-stream"

    assert server._pick_stream_id([]) is None
    assert server._pick_stream_id([{"isMain": True}, {"streamId": "  "}]) is None


def test_resolve_stream_id_direct_path_empty_or_invalid_not_cached() -> None:
    def handler(url: str) -> httpx.Response:
        if url.endswith("/sensor/cam-1/streams"):
            return _json_response(url, 200, [{"streamId": "   ", "isMain": True}])
        if url.endswith("/sensor/list"):
            return _json_response(url, 200, [])
        raise AssertionError(f"Unexpected URL: {url}")

    client = _FakeAsyncClient(handler)
    _reset_server_state(client)

    res = asyncio.run(server._resolve_stream_id("cam-1"))
    assert res is None
    assert "cam-1" not in server._sensor_cache


def test_resolve_stream_id_sensor_list_empty_or_invalid_not_cached() -> None:
    def handler(url: str) -> httpx.Response:
        if url.endswith("/sensor/front-door/streams"):
            return _json_response(url, 404, {"detail": "not found"})
        if url.endswith("/sensor/list"):
            return _json_response(
                url,
                200,
                [{"sensorId": "sensor-uuid-123", "name": "front-door"}],
            )
        if url.endswith("/sensor/sensor-uuid-123/streams"):
            return _json_response(url, 200, [])
        raise AssertionError(f"Unexpected URL: {url}")

    client = _FakeAsyncClient(handler)
    _reset_server_state(client)

    res = asyncio.run(server._resolve_stream_id("front-door"))
    assert res is None
    assert "front-door" not in server._sensor_cache


def test_resolve_stream_id_sensor_list_streams_error_not_cached() -> None:
    def handler(url: str) -> httpx.Response:
        if url.endswith("/sensor/front-door/streams"):
            return _json_response(url, 404, {"detail": "not found"})
        if url.endswith("/sensor/list"):
            return _json_response(
                url,
                200,
                [{"sensorId": "sensor-uuid-123", "name": "front-door"}],
            )
        if url.endswith("/sensor/sensor-uuid-123/streams"):
            return _json_response(url, 500, {"detail": "vst error"})
        raise AssertionError(f"Unexpected URL: {url}")

    client = _FakeAsyncClient(handler)
    _reset_server_state(client)

    res = asyncio.run(server._resolve_stream_id("front-door"))
    assert res is None
    assert "front-door" not in server._sensor_cache


def test_resolve_stream_id_recovers_after_empty_and_caches_valid_stream() -> None:
    streams_payloads = [
        [],
        [
            {"streamId": "sub-stream-uuid", "isMain": False},
            {"streamId": "main-stream-uuid", "isMain": True},
        ],
    ]
    call_idx = 0

    def handler(url: str) -> httpx.Response:
        nonlocal call_idx
        if url.endswith("/sensor/lobby-cam/streams"):
            return _json_response(url, 404, {})
        if url.endswith("/sensor/list"):
            return _json_response(
                url,
                200,
                [{"sensorId": "sensor-uuid-999", "name": "lobby-cam"}],
            )
        if url.endswith("/sensor/sensor-uuid-999/streams"):
            payload = streams_payloads[min(call_idx, len(streams_payloads) - 1)]
            call_idx += 1
            return _json_response(url, 200, payload)
        raise AssertionError(f"Unexpected URL: {url}")

    client = _FakeAsyncClient(handler)
    _reset_server_state(client)

    first = asyncio.run(server._resolve_stream_id("lobby-cam"))
    assert first is None
    assert "lobby-cam" not in server._sensor_cache

    second = asyncio.run(server._resolve_stream_id("lobby-cam"))
    assert second == "main-stream-uuid"
    assert server._sensor_cache["lobby-cam"] == "main-stream-uuid"

    calls_before = len(client.calls)
    third = asyncio.run(server._resolve_stream_id("lobby-cam"))
    assert third == "main-stream-uuid"
    assert len(client.calls) == calls_before


def test_resolve_video_url_skips_storage_when_stream_unresolved() -> None:
    def handler(url: str) -> httpx.Response:
        if url.endswith("/sensor/dock-cam/streams"):
            return _json_response(url, 404, {})
        if url.endswith("/sensor/list"):
            return _json_response(
                url,
                200,
                [{"sensorId": "sensor-uuid-dock", "name": "dock-cam"}],
            )
        if url.endswith("/sensor/sensor-uuid-dock/streams"):
            return _json_response(url, 200, [])
        if "/storage/file/" in url:
            raise AssertionError(f"Storage endpoint must not be called with unresolved stream: {url}")
        raise AssertionError(f"Unexpected URL: {url}")

    client = _FakeAsyncClient(handler)
    _reset_server_state(client)

    video_url = asyncio.run(
        server._resolve_video_url("dock-cam", "2026-01-01T00:00:00Z", "2026-01-01T00:01:00Z")
    )
    assert video_url is None
    assert not any("/storage/file/" in u for u in client.calls)
