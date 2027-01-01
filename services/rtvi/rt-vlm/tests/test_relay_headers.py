# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""CPU contracts for request-local Relay identity forwarding."""

import ast
import asyncio
import concurrent.futures
import io
import json
import os
import pickle
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Optional
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import numpy
import pytest
import torch
from api_models.captions import VlmQuery
from api_models.nim_compat import (
    ChatCompletionRequest,
)
from common import relay
from common.chunk_info import ChunkInfo
from common.relay import forwarded_headers
from common.service_exception import ServiceException
from models.base_vlm_model import VlmGenerationConfig
from models.openai_compat import openai_compat_model as compat
from openai import OpenAI

pytestmark = [pytest.mark.no_gpu, pytest.mark.test_in_ci]
SOURCE = Path(__file__).parents[1] / "src"
IDENTITY = {"x-relay-run": "run-1", "x-relay-trial": "trial_2"}


@pytest.mark.parametrize(
    "setting,enabled",
    [
        ("", False),
        ("x-relay-run", False),
        ("x-relay-run;x-relay-trial", False),
        ("x-relay-run,x-relay-trial", True),
        (" X-Relay-Run , X-RELAY-Trial ", True),
    ],
)
def test_server_allowlist_is_opt_in_and_blocks_sensitive_headers(
    setting, enabled, monkeypatch, caplog
):
    monkeypatch.setattr(relay, "_invalid_setting_warning_logged", False)
    incoming = {
        "X-Relay-Run": "run-1",
        "X-Relay-Trial": "trial_2",
        "Authorization": "secret",
        "Cookie": "secret",
        "Host": "host",
        "Content-Type": "json",
        "X-Unrelated": "unrelated",
    }
    env = {"VIA_VLM_FORWARD_HEADERS": setting}
    expected = IDENTITY if enabled else None
    assert forwarded_headers(incoming, env) == expected
    env["VIA_VLM_FORWARD_HEADERS"] = ",".join(
        [setting, "authorization,cookie,host,content-type,proxy-authorization,x-unrelated"]
    )
    assert forwarded_headers(incoming, env) == expected
    assert caplog.text.count("VIA_VLM_FORWARD_HEADERS must enable both") == (
        1 if not enabled else 0
    )


@pytest.mark.parametrize("name", ["x-relay-run", "x-relay-trial"])
@pytest.mark.parametrize("bad", ["a/b", "a b", ".run", "x" * 256, "a\n", "", None])
def test_invalid_identity_cannot_be_forwarded_partially(name, bad):
    incoming = dict(IDENTITY)
    if bad is None:
        del incoming[name]
    else:
        incoming[name] = bad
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
    model._generate_sync(
        query="WINDOW_METADATA question",
        chunks=[ChunkInfo(file="clip.mp4")],
        video_frames=[torch.zeros(3, 2)],
        video_frames_times=[[288.0, 289.0, 290.0]],
        generation_config=VlmGenerationConfig(forward_headers=identity),
    )
    call = model._client.chat.completions.create.call_args.kwargs
    assert call["extra_headers"] == identity
    content = call["messages"][0]["content"]
    assert len([item for item in content if item["type"] == "image_url"]) == 3
    assert "<288.0> <289.0> <290.0>" in content[-1]["text"]
    assert "WINDOW_METADATA" in content[-1]["text"]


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
    assert call["extra_headers"] == identity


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
            api_key="upstream-key",  # pragma: allowlist secret
            base_url="http://shim.example/v1",
            http_client=transport,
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


def _jpeg_frame():
    buffer = io.BytesIO()
    compat.Image.new("RGB", (8, 8)).save(buffer, format="JPEG")
    return numpy.frombuffer(buffer.getvalue(), dtype=numpy.uint8)


def test_langchain_forwarding_warning_at_client_creation(model, monkeypatch, caplog):
    monkeypatch.setenv("VIA_VLM_FORWARD_HEADERS", ",".join(IDENTITY))
    monkeypatch.setattr(compat, "AzureChatOpenAI", Mock())
    with caplog.at_level("WARNING"):
        model.configure_azure_openai()
    assert caplog.text.count("Relay header forwarding is not supported") == 1


def test_live_nim_sessions_keep_identity_on_create_frames_and_delete(model, monkeypatch):
    monkeypatch.setenv("VIA_VLM_STREAMING_NIM_ENABLED", "true")
    monkeypatch.delenv("VIA_VLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    model._endpoint = "http://shim.example/v1"
    requests = []

    def upstream(request, timeout):
        requests.append(request)
        if request.full_url.endswith("/frame"):
            reply = {"text": "answer", "token_count": 1}
        elif request.get_method() == "DELETE":
            reply = {}
        else:
            reply = {"session_id": f"session-{len(requests)}"}
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(compat.urlrequest, "urlopen", upstream)
    config = VlmGenerationConfig(forward_headers=dict(IDENTITY))
    first = model.start_streaming_vlm_session("stream-1", "What?", config)
    config.forward_headers["x-relay-run"] = "mutated"
    second = model.start_streaming_vlm_session("stream-2", "What?")
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        model._output_tpool = pool
        for session in (first, second):
            output = model.generate_streaming_vlm_step(
                session,
                "What?",
                [ChunkInfo(file="rtsp://camera")],
                video_frames=[[_jpeg_frame()]],
            ).result(timeout=5)
            assert output[0].output == "answer"
            model.end_streaming_vlm_session("unused", session)
    assert len(requests) == 6
    for index, request in enumerate(requests):
        headers = {key.lower(): value for key, value in request.header_items()}
        if index in (0, 2, 3):
            assert {key: headers[key] for key in IDENTITY} == IDENTITY
        else:
            assert not any(key in headers for key in IDENTITY)


def _server_functions(monkeypatch):
    """Compile actual handlers without importing unavailable GPU/GStreamer workers."""
    tree = ast.parse((SOURCE / "server/rtvi_vlm_server.py").read_text())
    names = {"chat_completions", "generate_captions", "_handle_text_only_chat"}
    functions = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name in names
    ]
    for node in functions:
        node.decorator_list = []
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            *functions,
        ],
        type_ignores=[],
    )
    namespace = {
        "json": json,
        "os": os,
        "asyncio": asyncio,
        "time": time,
        "uuid4": uuid4,
        "UUID": UUID,
        "logger": compat.logger,
        "ServiceException": ServiceException,
        "forwarded_headers": forwarded_headers,
        "sanitize_data_for_logging": lambda value: value,
        "_create_vlm_query": lambda values: VlmQuery(**values),
        "_prompt_requests_reasoning": lambda request: False,
    }
    exec(compile(ast.fix_missing_locations(module), "actual server handlers", "exec"), namespace)
    stub = ModuleType("server.rtvi_stream_handler")
    stub.RequestInfo = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "server.rtvi_stream_handler", stub)
    return namespace


@pytest.mark.parametrize("kind", ["text", "media", "captions"])
def test_routes_pass_identity_to_enqueue(monkeypatch, kind):
    namespace = _server_functions(monkeypatch)
    monkeypatch.setenv("VIA_VLM_FORWARD_HEADERS", ",".join(IDENTITY))
    observed = []

    def enqueue(**kwargs):
        observed.append(kwargs["vlm_query"])
        raise ServiceException("pipeline reached", "TestBoundary", 400)

    async def process(query, *args, **kwargs):
        enqueue(vlm_query=query)

    async def cleanup(*args):
        pass

    server = SimpleNamespace(
        _stream_handler=SimpleNamespace(
            get_models_info=lambda: SimpleNamespace(id="test-model", api_type=None),
            _vlm_pipeline=SimpleNamespace(enqueue_vlm_text_chunk=enqueue),
        ),
        _asset_manager=SimpleNamespace(get_asset=lambda asset_id: SimpleNamespace(is_live=False)),
        _process_vlm_request=process,
        _cleanup_temporary_chat_assets=cleanup,
    )
    server._handle_text_only_chat = lambda *args, **kwargs: namespace["_handle_text_only_chat"](
        server, *args, **kwargs
    )
    namespace["self"] = server
    request = SimpleNamespace(headers={**IDENTITY, "authorization": "client-secret"})
    asset = "00000000-0000-0000-0000-000000000001"
    if kind == "captions":
        body = VlmQuery(
            id=asset, model="test-model", prompt="What?", inference_mode="streaming_vlm"
        )
        call = namespace["generate_captions"](body, request)
    else:
        body = ChatCompletionRequest(
            model="test-model",
            messages=[{"role": "user", "content": "What?"}],
            **({"id": asset} if kind == "media" else {}),
        )
        call = namespace["chat_completions"](body, request)
    with pytest.raises(ServiceException, match="pipeline reached"):
        asyncio.run(call)
    assert len(observed) == 1
    assert observed[0]._forward_headers == IDENTITY
