# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Warm SDK and research fusion backends. The only query input is its text."""

import asyncio
import json
import time
from pathlib import Path

import numpy as np

from .gallery import CLIPS, digest
from .person_state import person_state_route

SYSTEM = "You are a helpful assistant that extracts search parameters from natural language queries. Return only valid JSON."
HERE = Path(__file__).resolve().parent
PERSON = json.loads((HERE / "person_state_prompt.json").read_text())["template"]
FAITHFUL = "\n".join((HERE / "faithful_v1.txt").read_text().splitlines()[2:])
ROWS = (
    "forced-cosmos",
    "forced-siglip-frames",
    "faithful-routed90",
    "person-state-photo",
)


def zscore(scores):
    valid = np.isfinite(scores)
    floor = float(np.min(scores[valid])) - 0.02 if valid.any() else 0.0
    values = np.where(valid, scores, floor)
    return (values - values.mean()) / values.std().clip(1e-6)


class GalleryVectors:
    def __init__(self, directory, manifest, device):
        import torch

        self.torch = torch
        self.device = device
        torch.set_num_threads(2)
        self.vectors, self.clips = {}, {}
        for leg, info in manifest["legs"].items():
            for name, sha in info["files"].items():
                if digest(directory / name) != sha:
                    raise ValueError(f"Gallery checksum differs: {name}")
            raw = np.memmap(
                directory / f"{leg}.f16",
                mode="r",
                dtype="<f2",
                shape=tuple(info["shape"]),
            )
            vectors = torch.as_tensor(np.array(raw, dtype=np.float32), device=device)
            self.vectors[leg] = torch.nn.functional.normalize(vectors, dim=1)
            with np.load(directory / f"{leg}.npz") as metadata:
                self.clips[leg] = torch.as_tensor(
                    metadata["clip"], dtype=torch.long, device=device
                )
                if leg == "frames":
                    self.tracks = torch.as_tensor(
                        metadata["track"], dtype=torch.long, device=device
                    )
        self.track_count = torch.bincount(self.tracks)
        self.track_clips = torch.empty_like(self.track_count)
        self.track_clips.scatter_(0, self.tracks, self.clips["frames"])

    def max_by(self, values, index, length):
        result = self.torch.full((length,), -self.torch.inf, device=self.device)
        return result.scatter_reduce_(0, index, values, reduce="amax")

    def score(self, cv, video):
        torch = self.torch

        def similarities(leg, vector):
            query = torch.as_tensor(vector, device=self.device)
            return self.vectors[leg] @ torch.nn.functional.normalize(query, dim=0)

        with torch.inference_mode():
            frames = similarities("frames", cv)
            maximum = self.max_by(frames, self.tracks, len(self.track_count))
            tau = 0.005
            total = torch.zeros_like(maximum).scatter_add_(
                0, self.tracks, ((frames - maximum[self.tracks]) / tau).exp()
            )
            pooled = maximum + tau * (total / self.track_count).clamp_min(1e-30).log()
            return (
                self.max_by(pooled, self.track_clips, CLIPS).cpu().numpy(),
                self.max_by(similarities("videos", video), self.clips["videos"], CLIPS)
                .cpu()
                .numpy(),
            )


class WarmSearch:
    def __init__(self, client, sdk, runtime, config, sensors, vectors=None):
        self.client, self.sdk, self.runtime, self.cfg = client, sdk, runtime, config
        self.sensor_index = {sensor: i for i, sensor in enumerate(sensors)}
        self.vectors = vectors

    async def post(self, url, body):
        response = await self.client.post(url, json=body)
        response.raise_for_status()
        return response.json()

    async def llm(self, system, text, max_tokens):
        reply = await self.post(
            self.cfg["llm_url"].rstrip("/") + "/v1/chat/completions",
            {
                "model": self.cfg["llm_model"],
                "temperature": 0,
                "max_tokens": max_tokens,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": text},
                ],
            },
        )
        choice = reply["choices"][0]
        if choice["finish_reason"] != "stop":
            raise ValueError(f"LLM completion ended with {choice['finish_reason']!r}")
        content = choice["message"]["content"].strip()
        return (
            content.removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )

    async def person_route(self, text):
        content = await self.llm(
            SYSTEM,
            PERSON.format(
                user_query=text,
                video_sources="No specific sources available",
                few_shot_examples="",
            ),
            160,
        )
        return person_state_route(json.loads(content), text)

    async def rewrite(self, text):
        reply = await self.llm(FAITHFUL, text, 520)
        plan = json.loads(reply[reply.find("{") : reply.rfind("}") + 1])
        faithful = plan["faithful"]
        if (
            not isinstance(faithful, str)
            or not faithful.strip()
            or len(faithful) > 1600
        ):
            raise ValueError("Invalid faithful decomposition")
        return faithful.strip()

    async def embedding(self, leg, text):
        if leg == "frames":
            reply = await self.post(
                self.runtime.rtvi_cv_endpoint.rstrip("/")
                + "/api/v1/generate_text_embeddings",
                {"text_input": text, "model": ""},
            )
            item = reply["data"][0]
            value, dim = (item["embedding"] if isinstance(item, dict) else item), 1152
        else:
            reply = await self.post(
                self.runtime.cosmos_embed_endpoint.rstrip("/")
                + "/v1/generate_text_embeddings",
                {"text_input": [text], "model": self.runtime.cosmos_embed_model},
            )
            value, dim = reply["data"][0]["embeddings"], 768
        vector = np.asarray(value, dtype=np.float32)
        if (
            vector.shape != (dim,)
            or not np.isfinite(vector).all()
            or not np.linalg.norm(vector) > 0
        ):
            raise ValueError(f"Invalid fresh {leg} query embedding")
        return vector

    async def search(self, row, text):
        start = time.perf_counter()
        rewrite_s = 0.0
        if row == "faithful-routed90":

            async def rewritten_frame_embedding():
                tick = time.perf_counter()
                faithful = await self.rewrite(text)
                llm_s = time.perf_counter() - tick
                return await self.embedding("frames", "A photo of " + faithful), llm_s

            async def timed_route():
                tick = time.perf_counter()
                return await self.person_route(text), time.perf_counter() - tick

            async with asyncio.TaskGroup() as group:
                planned = group.create_task(timed_route())
                frame = group.create_task(rewritten_frame_embedding())
                video = group.create_task(self.embedding("videos", text))
            route, routing_s = planned.result()
            cv, rewrite_s = frame.result()
            frame_scores, video_scores = self.vectors.score(cv, video.result())
            w = 0.9 if route == "embed" else 0.1
            scores = (1 - w) * zscore(frame_scores) + w * zscore(video_scores)
            order = np.argsort(-scores, kind="stable")
            packed = [(int(i), float(scores[i])) for i in order]
            backend = "exact-gallery-vector-fusion"
            sdk_timings = None
        else:
            route = (
                await self.person_route(text)
                if row == "person-state-photo"
                else "embed"
                if row == "forced-cosmos"
                else "attribute"
            )
            routing_s = (
                time.perf_counter() - start if row == "person-state-photo" else 0.0
            )
            payload = {
                "source_type": "video_file",
                "top_k": CLIPS,
                "timestamp_start": "2025-01-01T00:00:00Z",
                "timestamp_end": "2025-01-01T00:00:06Z",
                "original_query": text,
            }
            if route == "embed":
                payload.update(query=text, min_cosine_similarity=-1.0)
            else:
                payload.update(
                    attributes=["A photo of " + text.strip().rstrip(".") + "."],
                    frames_only=True,
                    candidate_limit=100000,
                    max_hits_per_source=1,
                )
            result = await self.sdk.search(search_mode=route, **payload)
            result.model_dump_json()
            if any(
                word in msg.lower()
                for msg in result.search_messages
                for word in ("failed", "unavailable", "degraded")
            ):
                raise RuntimeError(result.search_messages)
            ranked = {}
            for hit in result.data:
                if hit.critic_result is not None:
                    raise RuntimeError("Unexpected critic output")
                index = self.sensor_index.get(hit.sensor_id)
                if index is None:
                    # Stable indexed ID may differ from frontend display identity.
                    index = self.sensor_index[hit.sensor_id_raw]
                ranked.setdefault(index, hit.similarity)
            packed = list(ranked.items())
            backend = "warm-vss-sdk"
            sdk_timings = result.timings.model_dump() if result.timings else None
        data = {
            "route": route,
            "routing_s": routing_s,
            "rewrite_s": rewrite_s,
            "ranking": packed,
            "backend": backend,
            "sdk_timings": sdk_timings,
        }
        json.dumps(data, allow_nan=False)
        return {**data, "elapsed_s": time.perf_counter() - start}
