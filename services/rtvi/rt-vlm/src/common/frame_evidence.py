# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Frame provenance extensions shared by the chat response and its tests."""


def chat_frame_evidence(responses):
    """Preserve submission order; never infer a source-video offset from a request."""
    if any(
        getattr(getattr(response, "vlm_model_output", None), "submitted_frame_times", None) is None
        for response in responses
    ):
        return {}
    times = [
        time for response in responses for time in response.vlm_model_output.submitted_frame_times
    ]
    if not times:
        return {}
    return {
        "frame_times": times,
        "frame_count": len(times),
        "frame_time_origin": "submitted_media_pts",
    }
