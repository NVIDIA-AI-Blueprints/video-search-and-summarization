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
import queue
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Optional
from unittest.mock import Mock
from uuid import uuid4

import httpx
import numpy
import pytest
import torch
from api_models.captions import VlmQuery
from api_models.nim_compat import (
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionUsage,
    ChatMessage,
)
from common.chunk_info import ChunkInfo
from common.relay import forwarded_headers
from common.service_exception import ServiceException
from models.base_vlm_model import VlmGenerationConfig
from models.openai_compat import openai_compat_model as compat
from openai import OpenAI
from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient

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
        "X-Unrelated": "unrelated",
    }
    env = {"VIA_VLM_FORWARD_HEADERS": setting}
    expected = IDENTITY if setting else None
    assert forwarded_headers(incoming, env) == expected
    env["VIA_VLM_FORWARD_HEADERS"] = ",".join(
        [setting, "authorization,cookie,host,content-type,proxy-authorization,x-unrelated"]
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


def test_forwarding_does_not_leak_between_calls(model):
    messages = [{"role": "user", "content": "What?"}]
    model._generate_text_only_sync(messages, VlmGenerationConfig(forward_headers=IDENTITY))
    assert model._client.chat.completions.create.call_args.kwargs["extra_headers"] == IDENTITY
    model._generate_text_only_sync(messages, VlmGenerationConfig())
    assert model._client.chat.completions.create.call_args.kwargs["extra_headers"] is None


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


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("mode", ["enabled", "disabled", "invalid"])
def test_text_only_http_route_preserves_identity_to_generation(model, monkeypatch, stream, mode):
    """Run the actual route and text helper, replacing only unavailable worker plumbing."""
    tree = ast.parse((SOURCE / "server/rtvi_vlm_server.py").read_text())
    server_class = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "RTVIServer"
    )
    helper = next(
        n
        for n in server_class.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_handle_text_only_chat"
    )
    endpoint = next(
        n
        for n in ast.walk(server_class)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "chat_completions"
    )
    endpoint.decorator_list = []
    helper_class = ast.ClassDef(
        name="RouteServer", bases=[], keywords=[], body=[helper], decorator_list=[]
    )
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            helper_class,
            endpoint,
        ],
        type_ignores=[],
    )
    namespace = {
        "asyncio": asyncio,
        "os": os,
        "time": time,
        "json": json,
        "uuid4": uuid4,
        "logger": compat.logger,
        "forwarded_headers": forwarded_headers,
        "ChatCompletionChoice": ChatCompletionChoice,
        "ChatCompletionUsage": ChatCompletionUsage,
        "ChatCompletionResponse": ChatCompletionResponse,
        "EventSourceResponse": EventSourceResponse,
        "JSONResponse": JSONResponse,
        "ServiceException": ServiceException,
        "_create_vlm_query": lambda values: VlmQuery(**values),
        "_prompt_requests_reasoning": lambda request: False,
        "_build_chat_assistant_message": lambda content, reasoning: ChatMessage(
            role="assistant", content=content
        ),
    }
    exec(compile(ast.fix_missing_locations(module), "real text-only route", "exec"), namespace)
    stream_handler = ModuleType("server.rtvi_stream_handler")
    stream_handler.RequestInfo = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "server.rtvi_stream_handler", stream_handler)
    tokens = queue.Queue()
    observed = []

    def enqueue(**kwargs):
        query = kwargs["vlm_query"]
        observed.append(query)
        config = VlmGenerationConfig(forward_headers=query._forward_headers)
        result = model._generate_text_only_sync(kwargs["chat_messages"], config)[0]
        kwargs["on_chunk_result"](SimpleNamespace(error=None, vlm_model_output=result))
        tokens.put({"type": "token", "delta": result.output, "chunk_id": 0})
        tokens.put({"type": "done", "chunk_id": 0})

    server = namespace["RouteServer"]()
    server._stream_handler = SimpleNamespace(
        get_models_info=lambda: SimpleNamespace(id="test-model"),
        _vlm_pipeline=SimpleNamespace(
            enqueue_vlm_text_chunk=enqueue, get_token_stream_queue=lambda: tokens
        ),
    )
    namespace["self"] = server
    monkeypatch.setenv(
        "VIA_VLM_FORWARD_HEADERS", "x-relay-run,x-relay-trial" if mode != "disabled" else ""
    )

    async def dispatch(request):
        body = ChatCompletionRequest.model_validate(await request.json())
        result = await namespace["chat_completions"](body, request)
        return (
            result if isinstance(result, Response) else JSONResponse(result.model_dump(mode="json"))
        )

    app = Starlette(routes=[Route("/v1/chat/completions", dispatch, methods=["POST"])])
    headers = {**IDENTITY, "authorization": "client-secret"}
    if mode == "invalid":
        headers["x-relay-run"] = "bad/run"
    with TestClient(app) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=headers,
            json={
                "model": "test-model",
                "stream": stream,
                "messages": [{"role": "user", "content": "What?"}],
            },
        )
    assert response.status_code == 200
    assert "answer" in response.text
    assert observed[0].stream is stream
    expected = IDENTITY if mode == "enabled" else None
    assert observed[0]._forward_headers == expected
    call = model._client.chat.completions.create.call_args.kwargs
    assert call.get("extra_headers") == expected


def _jpeg_frame():
    buffer = io.BytesIO()
    compat.Image.new("RGB", (8, 8)).save(buffer, format="JPEG")
    return numpy.frombuffer(buffer.getvalue(), dtype=numpy.uint8)


def test_langchain_forwarding_warning_is_visible_and_once(model, caplog):
    model._model = Mock()
    config = VlmGenerationConfig(forward_headers=IDENTITY)
    with caplog.at_level("WARNING"):
        model._check_forward_headers(config)
        model._check_forward_headers(config)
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


@pytest.mark.parametrize("mode", ["enabled", "disabled", "invalid"])
def test_live_captions_http_route_passes_identity_to_pipeline(monkeypatch, mode):
    """Execute the live captions route up to its actual pipeline boundary."""
    tree = ast.parse((SOURCE / "server/rtvi_vlm_server.py").read_text())
    endpoint = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "generate_captions"
    )
    endpoint.decorator_list = []
    observed = []

    async def process(query, ids, **kwargs):
        observed.append(query)
        # Stop at the GPU pipeline boundary, after the route prepares the query.
        raise ServiceException("pipeline reached", "TestBoundary", 400)

    server = SimpleNamespace(
        _stream_handler=SimpleNamespace(get_models_info=lambda: SimpleNamespace(api_type=None)),
        _process_vlm_request=process,
    )
    namespace = {
        "self": server,
        "json": json,
        "logger": compat.logger,
        "sanitize_data_for_logging": lambda value: value,
        "forwarded_headers": forwarded_headers,
        "ServiceException": ServiceException,
    }
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            endpoint,
        ],
        type_ignores=[],
    )
    exec(compile(ast.fix_missing_locations(module), "live captions route", "exec"), namespace)
    stream_handler = ModuleType("server.rtvi_stream_handler")
    stream_handler.RequestInfo = SimpleNamespace()
    monkeypatch.setitem(sys.modules, "server.rtvi_stream_handler", stream_handler)
    monkeypatch.setenv(
        "VIA_VLM_FORWARD_HEADERS", "x-relay-run,x-relay-trial" if mode != "disabled" else ""
    )

    async def dispatch(request):
        query = VlmQuery.model_validate(await request.json())
        try:
            return await namespace["generate_captions"](query, request)
        except ServiceException as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    app = Starlette(routes=[Route("/v1/generate_captions", dispatch, methods=["POST"])])
    headers = {**IDENTITY, "authorization": "client-secret"}
    if mode == "invalid":
        headers["x-relay-run"] = "bad/run"
    with TestClient(app) as client:
        response = client.post(
            "/v1/generate_captions",
            headers=headers,
            json={
                "id": "00000000-0000-0000-0000-000000000001",
                "model": "test-model",
                "prompt": "What?",
                "inference_mode": "streaming_vlm",
            },
        )
    assert response.status_code == 400
    assert len(observed) == 1, response.text
    assert observed[0]._forward_headers == (IDENTITY if mode == "enabled" else None)
    assert observed[0].inference_mode == "streaming_vlm"
