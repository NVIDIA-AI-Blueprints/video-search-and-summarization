# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exact in-memory retrieval and person-consistent frame evidence pooling.

This module has no labels, dataset filenames, routing labels, critic or reranker.
All legs score every gallery clip before fusion, not a selected candidate list.
"""
from __future__ import annotations
import json
from pathlib import Path
import numpy as np
import torch


class FusionVectorEngine:
    def __init__(self, gallery: Path, device="cuda:1"):
        torch.set_num_threads(2)
        self.device = device
        self.manifest = json.loads((gallery / "gallery.json").read_text())
        self.nclips = len(self.manifest["clips"])
        self.vectors, self.metadata = {}, {}
        for leg, info in self.manifest["legs"].items():
            a = np.memmap(gallery / f"{leg}.f16", mode="r", dtype=np.float16, shape=tuple(info["shape"]))
            x = torch.from_numpy(np.array(a, dtype=np.float32)).to(device)
            self.vectors[leg] = torch.nn.functional.normalize(x, dim=1)
            m = np.load(gallery / f"{leg}-metadata.npz")
            self.metadata[leg] = {k: torch.as_tensor(m[k], device=device) for k in ("clip", "track", "confidence", "area")}
        self.ntracks = self.manifest["track_count"]
        fm = self.metadata["frames"]
        self.track_clip = torch.zeros(self.ntracks, dtype=torch.long, device=device)
        self.track_clip.scatter_(0, fm["track"].long(), fm["clip"].long())
        self.track_count = torch.bincount(fm["track"].long(), minlength=self.ntracks).clamp_min(1).float()

    def reduce_max(self, values, groups, n):
        result = torch.full((values.shape[0], n), -torch.inf, device=self.device)
        result.scatter_reduce_(1, groups.long().expand(values.shape[0], -1), values, reduce="amax", include_self=True)
        return result

    @torch.inference_mode()
    def score(self, cv, video, *, variants=True):
        cv = torch.nn.functional.normalize(torch.as_tensor(cv, dtype=torch.float32, device=self.device), dim=-1)
        video = torch.nn.functional.normalize(torch.as_tensor(video, dtype=torch.float32, device=self.device), dim=-1)
        if cv.ndim == 1:
            cv, video = cv[None, :], video[None, :]
        frames = cv @ self.vectors["frames"].T
        fm = self.metadata["frames"]
        outputs = {"frame_max": self.reduce_max(frames, fm["clip"], self.nclips), "video": self.reduce_max(video @ self.vectors["videos"].T, self.metadata["videos"]["clip"], self.nclips)}
        if variants:
            outputs["behavior_mean"] = self.reduce_max(cv @ self.vectors["tracks"].T, self.metadata["tracks"]["clip"], self.nclips)
            for cutoff in (0.5, 0.7, 0.85):
                scores = frames.masked_fill(fm["confidence"][None, :] < cutoff, -torch.inf)
                outputs[f"frame_conf{cutoff}"] = self.reduce_max(scores, fm["clip"], self.nclips)
            # Log-mean-exp first within the SAME person's track, then max
            # across tracks in each clip. One transient crop cannot dominate
            # as strongly as in max pooling. Computed stably around track max.
            maximum = self.reduce_max(frames, fm["track"], self.ntracks)
            offsets = frames - maximum.gather(1, fm["track"].long().expand(frames.shape[0], -1))
            for tau in (0.005, 0.01, 0.02, 0.05, 0.1):
                total = torch.zeros_like(maximum)
                total.scatter_add_(1, fm["track"].long().expand(frames.shape[0], -1), torch.exp(offsets / tau))
                pooled = maximum + tau * (total / self.track_count[None, :]).clamp_min(1e-30).log()
                outputs[f"track_lme{tau}"] = self.reduce_max(pooled, self.track_clip, self.nclips)
        return {name: tensor.cpu().numpy() for name, tensor in outputs.items()}

    @torch.inference_mode()
    def score_attributes(self, phrases):
        """Conjoin atomic appearance evidence BEFORE choosing a person/clip."""
        q = torch.nn.functional.normalize(torch.as_tensor(phrases, dtype=torch.float32, device=self.device), dim=-1)
        scores = q @ self.vectors["frames"].T
        fm = self.metadata["frames"]
        maximum = self.reduce_max(scores, fm["track"], self.ntracks)
        shifted = scores - maximum.gather(1, fm["track"].long().expand(scores.shape[0], -1))
        total = torch.zeros_like(maximum)
        total.scatter_add_(1, fm["track"].long().expand(scores.shape[0], -1), torch.exp(shifted / 0.02))
        pooled = maximum + .02 * (total / self.track_count).clamp_min(1e-30).log()
        valid = torch.isfinite(pooled).all(0)
        # Per-attribute score calibration uses gallery evidence, never labels.
        mu = pooled[:, valid].mean(1, keepdim=True)
        sd = pooled[:, valid].std(1, keepdim=True).clamp_min(1e-6)
        z = (pooled - mu) / sd
        z[:, ~valid] = -torch.inf
        results = {}
        for name, person in (("attribute_mean", z.mean(0)), ("attribute_min", z.min(0).values), ("attribute_logprob", torch.nn.functional.logsigmoid(z).mean(0))):
            results[name] = self.reduce_max(person[None, :], self.track_clip, self.nclips)[0].cpu().numpy()
        # An intentionally weaker control: clip-level conjunction can borrow
        # incompatible attributes from different people in the same clip.
        by_clip = self.reduce_max(pooled, self.track_clip, self.nclips)
        results["attribute_clip_or_control"] = by_clip.mean(0).cpu().numpy()
        return results
