# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""CPU contracts for submitted-frame provenance and timestamp alignment."""

import io
from types import SimpleNamespace
from unittest.mock import Mock

import numpy
import pytest
import torch
from api_models.nim_compat import ChatCompletionResponse
from common.chunk_info import ChunkInfo
from common.frame_evidence import chat_frame_evidence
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


def test_frame_response_extension_round_trips():
    response = ChatCompletionResponse(
        id="test",
        created=1,
        model="test",
        choices=[],
        frame_times=[0.2, 1.2],
        frame_count=2,
        frame_time_origin="submitted_media_pts",
    )
    payload = response.model_dump()
    assert payload["frame_times"] == [0.2, 1.2]
    assert payload["frame_count"] == 2
    assert payload["frame_time_origin"] == "submitted_media_pts"


def test_chat_response_uses_submitted_times_without_changing_decoded_times():
    chunks = [
        SimpleNamespace(
            frame_times=[0.2, 0.7, 1.2],
            vlm_model_output=SimpleNamespace(submitted_frame_times=[0.2, 1.2]),
        ),
        SimpleNamespace(
            frame_times=[2.0, 2.5, 3.0],
            vlm_model_output=SimpleNamespace(submitted_frame_times=[2.0, 3.0]),
        ),
    ]
    extensions = chat_frame_evidence(chunks)
    response = ChatCompletionResponse(id="test", created=1, model="test", choices=[], **extensions)
    assert response.frame_times == [0.2, 1.2, 2.0, 3.0]
    assert response.frame_count == 4
    assert response.frame_time_origin == "submitted_media_pts"
    assert chunks[0].frame_times == [0.2, 0.7, 1.2]
    assert chunks[1].frame_times == [2.0, 2.5, 3.0]
    assert chat_frame_evidence([SimpleNamespace(frame_times=[])]) == {}
    assert chat_frame_evidence([SimpleNamespace(frame_times=[0.2, 1.2])]) == {}
    chunks[1].vlm_model_output.submitted_frame_times = None
    assert chat_frame_evidence(chunks) == {}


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
    response = chat_frame_evidence(
        [SimpleNamespace(frame_times=result[0].submitted_frame_times, vlm_model_output=result[0])]
    )
    assert response["frame_times"] == [10.0, 12.0]
    assert response["frame_count"] == 2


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
    evidence = chat_frame_evidence(
        [
            SimpleNamespace(
                frame_times=[99.0],
                vlm_model_output=result[0],
            )
        ]
    )
    assert evidence["frame_times"] == [10.0, 11.0, 12.0]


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
    evidence = chat_frame_evidence([SimpleNamespace(vlm_model_output=result[0])])
    assert evidence["frame_times"] == [0.2, 0.7, 1.2]
    assert evidence["frame_count"] == 3
