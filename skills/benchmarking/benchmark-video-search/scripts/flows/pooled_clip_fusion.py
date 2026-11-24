# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Frozen retrieval-only scoring for the person-state attribute branch."""

import math

import numpy as np


def blend_query_embeddings(original, photo, gallery_mean):
    """Return the behavior query and its separately calibrated frame offset."""
    vectors = np.asarray((original, photo), dtype=np.float64)
    mean = np.asarray(gallery_mean, dtype=np.float64)
    norms = np.linalg.norm(vectors, axis=1)
    if (vectors.shape[1:] != mean.shape or not np.isfinite(mean).all()
            or not np.isfinite(norms).all() or not (norms > 0).all()):
        raise ValueError("Invalid SigLIP2 query vectors or gallery mean")
    blend = (vectors[0] / norms[0] + vectors[1] / norms[1]) / 2
    scale = math.hypot(*blend)
    if not scale:
        raise ValueError("SigLIP2 query vectors cancel")
    return blend.tolist(), tuple((-0.08 * float(value)) / scale for value in mean)


def rank_pooled_clips(axis, pool40, pool5, cosmos):
    """Fuse independent per-clip track winners in pinned sensor-ID tie order.

    Each retrieval leg contains shifted cosine frame scores (SigLIP2) or raw
    cosine video scores (Cosmos). The video leg covers the whole clip axis.
    Clips without native person evidence take the minimum observed native
    score before normalization.
    """
    large, small, video = dict(pool40), dict(pool5), dict(cosmos)
    if not large or large.keys() != small.keys() or set(axis) != video.keys() or large.keys() - video.keys():
        raise ValueError("Incomplete or incompatible retrieval legs")
    if len(large) != len(pool40) or len(small) != len(pool5) or len(video) != len(cosmos):
        raise ValueError("Duplicate clip in retrieval legs")
    native = {clip: 0.25 * (2 * small[clip] - 1) + 0.75 * (2 * score - 1)
              for clip, score in large.items()}
    order = sorted(axis, key=lambda clip: -native.get(clip, -math.inf))
    floor = min(native.values())
    image_scores = np.asarray([native.get(clip, floor) for clip in order], dtype=np.float64)
    video_scores = np.asarray([video[clip] for clip in order], dtype=np.float64)
    if not np.isfinite(image_scores).all() or not np.isfinite(video_scores).all():
        raise ValueError("Non-finite retrieval scores")
    image = (image_scores - floor) / (float(image_scores.max()) - floor or 1.0)
    video = (video_scores - video_scores.mean()) / (video_scores.std() or 1.0)
    fused = 0.95 * image ** 4 + 0.05 * video
    return [(order[i], float(fused[i])) for i in np.argsort(-fused, kind="stable")], native
