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

"""The pre-ingest wipe: the only code in this skill that deletes anything.

A default run deletes every uploaded **file** source on the deployment, then
waits until the searched indexes are empty, so the fresh ingest is the only
thing search can return. RTSP cameras, and any source it cannot positively
identify as an upload, are never deleted. ``--skip-ingest`` is
the only way to run without it. Deletion goes to VST, the video storage
service, and is irreversible: it removes the source's stored file.
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any
from urllib.parse import quote, urlparse

import requests

from .ingest_readiness import SEARCHED_INDEXES, indexed_counts

RTSP_SCHEME = "rtsp://"
#: A stream URL with one of these schemes is a live camera, never an upload.
CAMERA_SCHEMES = ("rtsp://", "rtsps://")

#: How long deleted sources' documents get to disappear before the wipe gives up.
WIPE_TIMEOUT_S = 180.0
WIPE_POLL_S = 5.0
#: An upload is listed before VST indexes its timeline; wait this long for it.
TIMELINE_WAIT_S = 15.0
#: How long VST gets to drop a deleted file's sensor and recordings.
CONFIRM_TIMEOUT_S = 30.0
CONFIRM_POLL_S = 3.0
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def is_rtsp(source: dict[str, Any]) -> bool:
    return source["url"].startswith(RTSP_SCHEME)


def _registered(vst_url: str) -> list[tuple[str, list[dict[str, Any]]]]:
    """``[(sensor_id, [stream, ...])]`` from VST's ``/sensor/streams``."""
    resp = requests.get(f"{vst_url.rstrip('/')}/vst/api/v1/sensor/streams", timeout=60)
    resp.raise_for_status()
    out = []
    for entry in resp.json() or []:
        if isinstance(entry, dict) and entry:
            sensor_id = next(iter(entry))
            streams = entry[sensor_id]
            out.append((sensor_id, [s for s in streams if isinstance(s, dict)] if isinstance(streams, list) else []))
    return out


def _classify(streams: list[dict[str, Any]]) -> tuple[str, dict[str, str]]:
    """``("upload" | "camera" | "unknown", {"name", "stream_id"})`` for one sensor.

    An upload is positively identified: one main stream with a stream ID and a
    non-empty URL that is not a camera scheme. A camera URL on any stream makes
    it a camera. Anything else -- a blank URL, which VIOS also reports for a
    disabled camera that still holds recordings, or a stream it cannot pin
    down -- is unknown and never deleted.
    """
    urls = [str(s.get("url") or "") for s in streams]
    main = [s for s in streams if s.get("isMain")]
    chosen = main[0] if len(main) == 1 else (streams[0] if len(streams) == 1 else None)
    info = {"name": str((chosen or (streams[0] if streams else {})).get("name") or "unknown"),
            "stream_id": str((chosen or {}).get("streamId") or "")}
    if any(u.lower().startswith(CAMERA_SCHEMES) for u in urls):
        return "camera", info
    if chosen is None or not info["stream_id"] or not str(chosen.get("url") or ""):
        return "unknown", info
    return "upload", info


def file_sources(vst_url: str) -> tuple[dict[str, dict[str, str]], list[str], list[str]]:
    """``({sensor_id: {"name", "stream_id"}} for uploads, [camera names], [unknown names])``.

    Only identified uploads are this eval's to delete. An RTSP camera indexes
    into dated indexes a ``video_file`` search never reads, and deleting one
    also deletes its VST storage.
    """
    try:
        registered = _registered(vst_url)
    except Exception as e:
        raise SystemExit(f"ABORTED: could not list sensors at {vst_url} ({type(e).__name__}: {e})") from e
    uploads: dict[str, dict[str, str]] = {}
    cameras, unknown = [], []
    for sensor_id, streams in registered:
        kind, info = _classify(streams)
        if kind == "upload":
            uploads[sensor_id] = info
        else:
            (cameras if kind == "camera" else unknown).append(info["name"])
    return uploads, sorted(cameras), sorted(unknown)


def _timeline(vst_url: str, stream_id: str) -> list[dict[str, Any]] | None:
    """A stream's recorded segments; None when VST lists none for it.

    A stream VST lists without usable segments raises: concluding "nothing
    to reclaim" from an unreadable timeline would leave the file.
    """
    resp = requests.get(f"{vst_url.rstrip('/')}/vst/api/v1/storage/timelines", timeout=60)
    resp.raise_for_status()
    # VST answers ``null`` once it holds no recording at all.
    timelines = resp.json()
    if timelines is None:
        return None
    if not isinstance(timelines, dict):
        raise ValueError(f"unexpected timelines response: {type(timelines).__name__}")
    if stream_id not in timelines or timelines[stream_id] == []:
        return None
    segments = timelines[stream_id]
    if not isinstance(segments, list) or not all(
        isinstance(seg, dict) and seg.get("startTime") and seg.get("endTime") for seg in segments
    ):
        raise ValueError(f"VST lists {stream_id} without a usable recorded segment")
    return segments


def _span(segments: list[dict[str, Any]]) -> tuple[str, str]:
    """The first start and last end across recorded segments."""
    def _parsed(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    start = min((seg["startTime"] for seg in segments), key=_parsed)
    end = max((seg["endTime"] for seg in segments), key=_parsed)
    return start, end


def _ok(resp: requests.Response) -> int:
    """A delete's status; 404 means it is already gone."""
    if resp.status_code != 404:
        resp.raise_for_status()
    return resp.status_code


def delete_file_source(
    vst_url: str, sensor_id: str, stream_id: str,
    sleep: Any = time.sleep, clock: Any = time.monotonic,
) -> int:
    """Delete one uploaded file through VST, as ``vss vios delete --type video`` does.

    The storage delete over the recorded span removes the file and its sensor.
    An upload whose timeline has not appeared within ``TIMELINE_WAIT_S`` is
    refused rather than deregistered: dropping its sensor would orphan the
    stored file. Returns the last HTTP status.
    """
    base = vst_url.rstrip("/")
    started = clock()
    segments = _timeline(vst_url, stream_id)
    while segments is None and clock() - started < TIMELINE_WAIT_S:
        sleep(CONFIRM_POLL_S)
        segments = _timeline(vst_url, stream_id)
    if segments is None:
        raise RuntimeError(
            f"VST has no recorded timeline for stream {stream_id} after {TIMELINE_WAIT_S:.0f}s, "
            "so its stored file cannot be located; not deregistering it"
        )
    start, end = _span(segments)
    status = _ok(requests.delete(
        f"{base}/vst/api/v1/storage/file/{quote(stream_id, safe='')}",
        params={"startTime": start, "endTime": end},
        timeout=60,
    ))
    if any(sid == sensor_id for sid, _streams in _registered(vst_url)):
        status = _ok(requests.delete(f"{base}/vst/api/v1/sensor/{quote(sensor_id, safe='')}", timeout=60))
    return status


def _confirm_removed(
    vst_url: str, sensor_id: str, stream_id: str, sleep: Any, clock: Any,
) -> str | None:
    """None once VST lists neither the sensor nor a recording; else what remains."""
    started = clock()
    while True:
        left = []
        if any(sid == sensor_id for sid, _streams in _registered(vst_url)):
            left.append("its sensor is still registered")
        segments = _timeline(vst_url, stream_id)
        if segments:
            left.append(f"VST still holds {len(segments)} recorded segment(s), possibly protected")
        if not left:
            return None
        if clock() - started >= CONFIRM_TIMEOUT_S:
            return "; ".join(left)
        sleep(CONFIRM_POLL_S)


def clear_all_videos(
    vst_url: str, agent_endpoint: str | None = None,
    sleep: Any = time.sleep, clock: Any = time.monotonic,
) -> dict[str, Any]:
    """Delete every identified uploaded video; cameras and unknown sources stay.

    Lists against the SAME resolved VST origin the rest of the run uses, so the
    wipe cannot list one host and delete from another. With ``agent_endpoint``
    (the agent ingest flows) each video is deleted through the agent, which
    also clears its Elasticsearch documents, so the wipe works with VIOS
    webhooks off; without one it is deleted through VST. Either way a video
    counts as deleted only once VST lists neither its sensor nor a recording.
    Prints the full inventory first, so the log shows what the wipe removed.
    """
    uploads, rtsp, unknown = file_sources(vst_url)
    if rtsp:
        print(f"  Keeping {len(rtsp)} RTSP source(s); this eval never reads their indexes: {rtsp[:10]}")
    if unknown:
        print(f"  Keeping {len(unknown)} source(s) that are not identifiably uploads "
              f"(no stream URL, or no single main stream): {unknown[:10]}")

    if not uploads:
        print("  No videos found to delete.")
        return {"found": 0, "deleted": 0, "failed": [], "names": [], "kept_rtsp": rtsp, "kept_unknown": unknown}

    print(f"  Deleting {len(uploads)} video(s) from {agent_endpoint or vst_url}:")
    for sensor_id, info in uploads.items():
        print(f"    - {info['name']}  ({sensor_id})")

    deleted, failed = 0, []
    for sensor_id, info in uploads.items():
        name, stream_id = info["name"], info["stream_id"]
        try:
            if agent_endpoint:
                status = _ok(requests.delete(f"{agent_endpoint.rstrip('/')}/api/v1/videos/{sensor_id}", timeout=60))
            else:
                status = delete_file_source(vst_url, sensor_id, stream_id, sleep=sleep, clock=clock)
            left = _confirm_removed(vst_url, sensor_id, stream_id, sleep, clock)
            if left:
                raise RuntimeError(f"delete returned {status} but {left}")
            deleted += 1
            print(f"    deleted {name} -> {status}")
        except Exception as e:  # noqa: BLE001
            failed.append(name)
            print(f"    FAILED {name}: {e}")

    print(f"  Deleted {deleted}/{len(uploads)} video(s)")
    return {
        "found": len(uploads), "deleted": deleted, "failed": failed,
        "names": [i["name"] for i in uploads.values()], "kept_rtsp": rtsp, "kept_unknown": unknown,
    }


def _host(url: str) -> str | None:
    """The URL's hostname, with every loopback spelling as one host."""
    host = urlparse(url).hostname
    return "localhost" if host in LOOPBACK_HOSTS else host


def check_cleanup_hosts(endpoint: str, vst_url: str, ingress_url: str) -> None:
    """Abort unless VST, the ingress and ``--endpoint`` are on one host.

    Sources are listed from and deleted through VST, and the ingress confirms
    their documents are gone. On two hosts, what was read from one
    stack would be deleted from, or checked against, another. Two URLs on one
    host are not proven to be one deployment; this catches only a host mismatch.
    An endpoint with no hostname aborts: two host-less URLs would compare equal.
    """
    host = _host(endpoint)
    if not host:
        raise SystemExit(
            f"ABORTED: --endpoint ({endpoint}) has no hostname, so the wipe cannot check that "
            "--vst-url and --ingress-url are on its host. Pass --endpoint as http(s)://HOST:PORT."
        )
    for flag, url in (("--vst-url", vst_url), ("--ingress-url", ingress_url)):
        if _host(url) != host:
            raise SystemExit(
                f"ABORTED: {flag} ({url}) and --endpoint ({endpoint}) are on different hosts, "
                "so the wipe could delete from the wrong deployment. Pass a "
                f"{flag} on the endpoint's host."
            )


def _index_state(vst_url: str, ingress_url: str) -> tuple[dict[str, str], dict[str, int]]:
    """The file sources and the searched-index counts; RTSP cameras are not counted."""
    sources, _rtsp, _unknown = file_sources(vst_url)
    try:
        counts = indexed_counts(ingress_url)
    except (requests.RequestException, ValueError) as e:
        raise SystemExit(
            f"ABORTED: could not count documents through the ingress at {ingress_url} "
            f"({type(e).__name__}: {e}). Pass --ingress-url."
        ) from e
    return sources, counts


def wipe_index(
    vst_url: str,
    ingress_url: str,
    agent_endpoint: str | None = None,
    timeout_s: float = WIPE_TIMEOUT_S,
    poll_s: float = WIPE_POLL_S,
    clock: Any = time.monotonic,
    sleep: Any = time.sleep,
) -> dict[str, Any]:
    """Leave no VST file source and no searched document, so the ingest is fresh.

    Clean means both: VST alone misses documents an aborted ingest left with
    no source, and search returns those. RTSP cameras are left registered.
    Only sources can be deleted from
    here -- the ingress refuses ``_delete_by_query`` -- and each deletion's
    cleanup webhooks empty that source's documents. The state is re-read until
    it is empty on two polls in a row: one empty read can land between a late
    write and its cleanup.
    """
    sources, counts = _index_state(vst_url, ingress_url)
    record: dict[str, Any] = {"clean_before": not sources and not any(counts.values()),
                              "sources_before": len(sources), "documents_before": counts}
    if record["clean_before"]:
        print("  Index is clean: no file sources, no documents. Ingesting fresh.")
        return {**record, "deleted": 0, "waited_s": 0.0}

    detail = "  ".join(f"{k}={v}" for k, v in counts.items())
    if not sources:
        raise SystemExit(_orphans_message(counts, "no VST file source owns them", _kept_unknown(vst_url)))

    print(f"  Not clean: {len(sources)} file source(s); documents {detail}. Deleting every file source.")
    cleared = clear_all_videos(vst_url, agent_endpoint)
    if cleared.get("failed"):
        raise SystemExit(
            f"ABORTED: {len(cleared['failed'])} source(s) could not be deleted: {cleared['failed'][:10]}\n"
            "  They would stay searchable next to the fresh ingest. Delete them by hand and rerun."
        )

    started = clock()
    empty_reads = 0
    while True:
        sources, counts = _index_state(vst_url, ingress_url)
        empty_reads = empty_reads + 1 if not sources and not any(counts.values()) else 0
        if empty_reads >= 2:
            break
        if clock() - started >= timeout_s:
            if sources:
                raise SystemExit(
                    f"ABORTED: {len(sources)} file source(s) still registered {timeout_s:.0f}s after "
                    f"deleting every file source: {sorted(i['name'] for i in sources.values())[:10]}\n"
                    "  Something is uploading videos. Stop it and rerun."
                )
            raise SystemExit(_orphans_message(
                counts, f"still there {timeout_s:.0f}s after deleting every file source", cleared.get("kept_unknown", [])
            ))
        sleep(poll_s)

    waited = round(clock() - started, 1)
    print(f"  Index empty after {waited}s; deleted {cleared['deleted']} file source(s).")
    return {
        **record, "deleted": cleared["deleted"], "names": cleared.get("names", []),
        "kept_rtsp": cleared.get("kept_rtsp", []), "kept_unknown": cleared.get("kept_unknown", []),
        "waited_s": waited,
    }


def _kept_unknown(vst_url: str) -> list[str]:
    """Sources the wipe kept because it could not identify them as uploads."""
    return file_sources(vst_url)[2]


def _orphans_message(counts: dict[str, int], why: str, unknown: list[str] | None = None) -> str:
    detail = "  ".join(f"{k}={v}" for k, v in counts.items() if v)
    indexes = " ".join(SEARCHED_INDEXES.values())
    hint = (
        f"\n  The wipe kept {len(unknown)} source(s) it could not identify as uploads: {unknown[:10]}.\n"
        "  If they are uploads, delete them with `vss vios delete --type video` and rerun."
        if unknown else ""
    )
    return (
        f"ABORTED: documents with no source are left in the searched indexes ({detail}); {why}.\n"
        "  Search would return them next to the fresh ingest, and the ingress refuses deletes.\n"
        "  A file source was deleted without its cleanup webhook emptying them, or an upload is\n"
        "  still being processed. If something is still writing, wait and rerun; otherwise\n"
        f"  delete them on the Elasticsearch host (_delete_by_query, match_all) from: {indexes}"
        + hint
    )
