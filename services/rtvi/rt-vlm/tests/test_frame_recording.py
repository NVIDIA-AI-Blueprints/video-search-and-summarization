# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Record submitted frames independently of the public chat response."""

import io
from types import SimpleNamespace
from unittest.mock import Mock

import numpy
import pytest
import torch
from common.chunk_info import ChunkInfo
from models.base_vlm_model import VlmGenerationConfig
from models.openai_compat import openai_compat_model as compat

pytestmark = [pytest.mark.no_gpu, pytest.mark.test_in_ci]
IDENTITY = {"x-relay-run": "run-1", "x-relay-trial": "trial_2"}


@pytest.fixture
def model():
    instance = object.__new__(compat.CompOpenAIModel)
    instance._client = Mock()
    instance._model = None
    instance._model_name = "test-model"
    instance._nvSecretConfigured = False
    instance._client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="answer"))], usage=None
    )
    return instance


@pytest.mark.parametrize("identity", [None, IDENTITY])
def test_fallback_prompt_and_metadata_exclude_frames_not_sent(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "true")
    monkeypatch.setattr(compat, "video_embeds_to_mp4_base64", lambda *args: (None, None))

    def encode(tensor, index):
        if index == 0:
            raise ValueError("bad frame")
        return "AA=="

    monkeypatch.setattr(compat, "tensor_to_base64_jpeg", encode)
    result = model._generate_sync(
        query="What?",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(20, 2)],
        video_frames_times=[list(map(float, range(20)))],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    submitted = result[0].submitted_frame_times
    assert submitted == [2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0, 16.0, 19.0]
    assert len([item for item in content if item["type"] == "image_url"]) == 9
    assert "<0.0>" not in content[-1]["text"]
    assert "<1.0>" not in content[-1]["text"]
    assert all(f"<{t}>" in content[-1]["text"] for t in submitted)
    assert "timestamp 2.0 seconds" in content[-1]["text"]
    assert "timestamp 19.0 seconds" in content[-1]["text"]


def _jpeg_frame():
    buffer = io.BytesIO()
    compat.Image.new("RGB", (8, 8)).save(buffer, format="JPEG")
    return numpy.frombuffer(buffer.getvalue(), dtype=numpy.uint8)


@pytest.mark.parametrize("decoder", ["pyav", "opencv"])
def test_mp4_conversion_rejects_partial_decoding(monkeypatch, tmp_path, decoder):
    frames = [_jpeg_frame() for _ in range(3)]
    partial = [torch.zeros(3, 8, 8, dtype=torch.uint8)] * 2
    monkeypatch.setattr(compat, "_decode_jpegs_gpu", lambda frames: None)
    monkeypatch.setattr(
        compat, "_decode_jpegs_pyav", lambda frames: partial if decoder == "pyav" else []
    )
    monkeypatch.setattr(compat, "_decode_jpegs_cpu", lambda frames: partial)
    encoders = [Mock(return_value=True) for _ in range(3)]
    for name, encoder in zip(
        ("_encode_h264_nvenc", "_encode_h264_pyav", "_encode_h264_cpu"), encoders
    ):
        monkeypatch.setattr(compat, name, encoder)
    assert compat.video_embeds_to_mp4_base64(frames, [10.0, 11.0, 12.0], str(tmp_path)) == (
        None,
        None,
    )
    for encoder in encoders:
        encoder.assert_not_called()


@pytest.mark.parametrize("identity", [None, IDENTITY])
def test_partial_mp4_decode_falls_back_to_exact_jpeg_evidence(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "true")
    frames = [_jpeg_frame(), numpy.array([255, 216, 0], dtype=numpy.uint8), _jpeg_frame()]
    monkeypatch.setattr(compat, "_decode_jpegs_gpu", lambda frames: None)
    monkeypatch.setattr(compat, "_decode_jpegs_pyav", lambda frames: [])
    monkeypatch.setattr(
        compat, "_decode_jpegs_cpu", lambda frames: [numpy.zeros((8, 8, 3), dtype=numpy.uint8)] * 2
    )
    result = model._generate_sync(
        query="What?",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[frames],
        video_frames_times=[[10.0, 11.0, 12.0]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    assert result[0].submitted_frame_times == [10.0, 12.0]
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert [item["type"] for item in content] == ["image_url", "image_url", "text"]
    assert "<10.0> <12.0>" in content[-1]["text"]
    assert "<11.0>" not in content[-1]["text"]


@pytest.mark.parametrize("identity", [None, IDENTITY])
def test_successful_mp4_keeps_exact_submission_sequence(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "true")
    monkeypatch.setattr(compat, "video_embeds_to_mp4_base64", lambda *args: ("AA==", 2.0))
    monkeypatch.setattr(
        compat, "tensor_to_base64_jpeg", Mock(side_effect=AssertionError("no fallback"))
    )
    result = model._generate_sync(
        query="What?",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(3, 2)],
        video_frames_times=[[10.0, 11.0, 12.0]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    assert result[0].submitted_frame_times == [10.0, 11.0, 12.0]
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert content[0]["type"] == "video_url"
    assert "<10.0> <11.0> <12.0>" in content[-1]["text"]


@pytest.mark.parametrize("identity", [None, IDENTITY])
def test_direct_jpeg_evidence_matches_submitted_images(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "false")
    monkeypatch.setattr(compat, "tensor_to_base64_jpeg", lambda tensor, index: "AA==")
    result = model._generate_sync(
        query="What?",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(3, 2)],
        video_frames_times=[[0.2, 0.7, 1.2]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    assert result[0].submitted_frame_times == [0.2, 0.7, 1.2]
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert len([item for item in content if item["type"] == "image_url"]) == 3


def test_frame_timestamp_mismatch_stops_before_decoding(monkeypatch, tmp_path):
    decoders = [Mock() for _ in range(3)]
    for name, decoder in zip(
        ("_decode_jpegs_gpu", "_decode_jpegs_pyav", "_decode_jpegs_cpu"), decoders
    ):
        monkeypatch.setattr(compat, name, decoder)
    assert compat.video_embeds_to_mp4_base64([_jpeg_frame()] * 3, [1.0, 2.0], str(tmp_path)) == (
        None,
        None,
    )
    for decoder in decoders:
        decoder.assert_not_called()


@pytest.mark.parametrize("identity", [None, IDENTITY])
def test_all_failed_jpegs_record_an_explicit_empty_sequence(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "true")
    monkeypatch.setattr(compat, "video_embeds_to_mp4_base64", lambda *args: (None, None))
    monkeypatch.setattr(compat, "tensor_to_base64_jpeg", Mock(side_effect=ValueError("bad frame")))
    result = model._generate_sync(
        query="What?",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(2, 2)],
        video_frames_times=[[1.0, 2.0]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    assert result[0].submitted_frame_times == []
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    assert all(item["type"] == "text" for item in content)
