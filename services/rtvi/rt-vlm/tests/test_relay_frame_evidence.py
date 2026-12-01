# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""CPU contracts for request identity and the exact submitted image sequence."""

import ast
import asyncio
import pickle
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

import httpx
import pytest
import torch
from openai import OpenAI

from api_models.captions import VlmQuery
from api_models.nim_compat import ChatCompletionResponse
from common.chunk_info import ChunkInfo
from common.frame_evidence import chat_frame_evidence
from common.relay import batch_generation_config, forwarded_headers
from models.base_vlm_model import VlmGenerationConfig
from models.openai_compat import openai_compat_model as compat

pytestmark = [pytest.mark.no_gpu, pytest.mark.test_in_ci]
SOURCE = Path(__file__).parents[1] / "src"
IDENTITY = {"x-relay-run": "run-1", "x-relay-trial": "trial_2"}


@pytest.mark.parametrize(
    "setting", ["", "x-relay-run,x-relay-trial", " X-Relay-Run , X-RELAY-Trial "]
)
def test_server_allowlist_is_opt_in_and_blocks_sensitive_headers(setting):
    incoming = {
        "X-Relay-Run": "run-1",
        "X-Relay-Trial": "trial_2",
        "Authorization": "secret",
        "Cookie": "secret",
        "Host": "host",
        "Content-Type": "json",
    }
    env = {"VIA_VLM_FORWARD_HEADERS": setting}
    expected = IDENTITY if setting else None
    assert forwarded_headers(incoming, env) == expected
    env["VIA_VLM_FORWARD_HEADERS"] = ",".join(
        [setting, "authorization,cookie,host,content-type,proxy-authorization"]
    )
    assert forwarded_headers(incoming, env) == expected


@pytest.mark.parametrize("bad", ["a/b", "a b", ".run", "x" * 256, "a\n", ""])
def test_invalid_identity_cannot_be_forwarded_partially(bad):
    incoming = {**IDENTITY, "x-relay-run": bad}
    assert forwarded_headers(incoming, {"VIA_VLM_FORWARD_HEADERS": ",".join(IDENTITY)}) is None


def test_query_private_identity_crosses_serialization_without_becoming_api_input():
    query = VlmQuery(id="00000000-0000-0000-0000-000000000001", prompt="What?", model="test-model")
    query._forward_headers = dict(IDENTITY)
    assert "_forward_headers" not in query.model_dump()
    assert "_forward_headers" not in VlmQuery.model_json_schema()["properties"]
    assert pickle.loads(pickle.dumps(query))._forward_headers == IDENTITY
    config = VlmGenerationConfig(forward_headers=dict(IDENTITY))
    assert pickle.loads(pickle.dumps(config)).forward_headers == IDENTITY


def test_pipeline_copies_identity_into_picklable_config():
    # Execute the real converter without importing the GPU/GStreamer pipeline.
    tree = ast.parse((SOURCE / "vlm_pipeline/vlm_pipeline.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "VlmRequestParams")
    cls.body = [
        n
        for n in cls.body
        if isinstance(n, ast.AnnAssign)
        or isinstance(n, ast.FunctionDef)
        and n.name == "from_vlm_query"
    ]
    namespace = {
        "__name__": __name__,
        "dataclass": dataclass,
        "Optional": Optional,
        "VlmGenerationConfig": VlmGenerationConfig,
        "VlmQuery": VlmQuery,
    }
    exec(compile(ast.Module(body=[cls], type_ignores=[]), "pipeline converter", "exec"), namespace)
    query = VlmQuery(id="00000000-0000-0000-0000-000000000001", prompt="What?", model="test-model")
    query._forward_headers = dict(IDENTITY)
    converted = namespace["VlmRequestParams"].from_vlm_query(query)
    assert converted.vlm_generation_config.forward_headers == IDENTITY
    query._forward_headers["x-relay-run"] = "changed"
    assert converted.vlm_generation_config.forward_headers == IDENTITY


@pytest.mark.parametrize("second", [IDENTITY, None, {**IDENTITY, "x-relay-trial": "other"}])
def test_mixed_batch_drops_identity_without_mutating_requests(second):
    first = VlmGenerationConfig(forward_headers=dict(IDENTITY))
    params = [
        SimpleNamespace(vlm_generation_config=first),
        SimpleNamespace(vlm_generation_config=VlmGenerationConfig(forward_headers=second)),
    ]
    result = batch_generation_config(params)
    assert result.forward_headers == (IDENTITY if second == IDENTITY else None)
    assert first.forward_headers == IDENTITY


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
def test_visual_sdk_call_preserves_frame_prompt_and_optional_headers(model, monkeypatch, identity):
    monkeypatch.setenv("REMOTE_VIDEO_INPUT", "false")
    monkeypatch.setattr(compat, "tensor_to_base64_jpeg", lambda tensor, index: "AA==")
    result = model._generate_sync(
        query="WINDOW_METADATA question",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(3, 2)],
        video_frames_times=[[288.0, 289.0, 290.0]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    call = model._client.chat.completions.create.call_args.kwargs
    assert ("extra_headers" in call) == bool(identity)
    if identity:
        assert call["extra_headers"] == IDENTITY
    content = call["messages"][0]["content"]
    assert len([item for item in content if item["type"] == "image_url"]) == 3
    assert "<288.0> <289.0> <290.0>" in content[-1]["text"]
    assert "WINDOW_METADATA" in content[-1]["text"]
    assert result[0].submitted_frame_times == [288.0, 289.0, 290.0]


def test_fallback_prompt_and_metadata_exclude_frames_not_sent(model, monkeypatch):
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
        generation_config=VlmGenerationConfig(forward_headers=IDENTITY),
    )
    content = model._client.chat.completions.create.call_args.kwargs["messages"][0]["content"]
    submitted = result[0].submitted_frame_times
    assert len(submitted) == 9
    assert len([item for item in content if item["type"] == "image_url"]) == 9
    assert "<0.0>" not in content[-1]["text"]
    assert "<1.0>" not in content[-1]["text"]
    assert all(f"<{t}>" in content[-1]["text"] for t in submitted)


@pytest.mark.parametrize("identity", [None, IDENTITY])
@pytest.mark.parametrize("stream", [False, True])
def test_text_sdk_paths_forward_only_request_local_headers(model, identity, stream):
    config = VlmGenerationConfig(forward_headers=identity)
    if stream:
        model._client.chat.completions.create.return_value = [
            SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="answer"))])
        ]

        async def collect():
            return [
                part
                async for part in model.generate_text_only_stream(
                    [{"role": "user", "content": "What?"}], config
                )
            ]

        assert asyncio.run(collect()) == ["answer"]
    else:
        assert (
            model._generate_text_only_sync([{"role": "user", "content": "What?"}], config)[0].output
            == "answer"
        )
    call = model._client.chat.completions.create.call_args.kwargs
    assert ("extra_headers" in call) == bool(identity)
    if identity:
        assert call["extra_headers"] == identity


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


def test_chat_response_uses_one_chunk_frame_times():
    extensions = chat_frame_evidence(
        [
            SimpleNamespace(
                frame_times=[0.2, 1.2],
                vlm_model_output=SimpleNamespace(submitted_frame_times=[0.2, 1.2]),
            )
        ]
    )
    response = ChatCompletionResponse(id="test", created=1, model="test", choices=[], **extensions)
    assert response.frame_times == [0.2, 1.2]
    assert response.frame_count == 2
    assert response.frame_time_origin == "submitted_media_pts"
    assert chat_frame_evidence([SimpleNamespace(frame_times=[])]) == {}
    assert chat_frame_evidence([SimpleNamespace(frame_times=[0.2, 1.2])]) == {}


def test_forwarding_does_not_leak_between_calls(model):
    messages = [{"role": "user", "content": "What?"}]
    model._generate_text_only_sync(messages, VlmGenerationConfig(forward_headers=IDENTITY))
    assert model._client.chat.completions.create.call_args.kwargs["extra_headers"] == IDENTITY
    model._generate_text_only_sync(messages, VlmGenerationConfig())
    assert "extra_headers" not in model._client.chat.completions.create.call_args.kwargs


def test_openai_sdk_delivers_identity_to_upstream_without_leaking(model):
    observed = []

    def upstream(request):
        observed.append(request)
        return httpx.Response(
            200,
            json={
                "id": "test",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "answer"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(upstream)) as transport:
        model._client = OpenAI(
            api_key="upstream-key", base_url="http://shim.example/v1", http_client=transport
        )
        model._generate_text_only_sync(
            [{"role": "user", "content": "What?"}], VlmGenerationConfig(forward_headers=IDENTITY)
        )
        model._generate_text_only_sync(
            [{"role": "user", "content": "What?"}], VlmGenerationConfig()
        )
    assert observed[0].headers["x-relay-run"] == IDENTITY["x-relay-run"]
    assert observed[0].headers["x-relay-trial"] == IDENTITY["x-relay-trial"]
    assert observed[0].headers["authorization"] == "Bearer upstream-key"
    assert "x-relay-run" not in observed[1].headers
    assert "x-relay-trial" not in observed[1].headers
    assert observed[0].content == observed[1].content
