# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Wire-format and persistence boundary for recorded submitted-frame evidence."""

import ast
import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import UUID, uuid4

import pytest
from api_models.captions import VlmQuery
from api_models.nim_compat import (
    ChatCompletionChoice,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionUsage,
    ChatMessage,
)
from common.frame_evidence import chat_frame_evidence
from common.logger import logger
from common.relay import forwarded_headers
from common.service_exception import ServiceException
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

pytestmark = [pytest.mark.no_gpu, pytest.mark.test_in_ci]
SOURCE = Path(__file__).parents[1] / "src"


@pytest.mark.parametrize(
    "sequences,expected",
    [
        ([[0.2, 1.2], [2.0]], [0.2, 1.2, 2.0]),
        ([[], []], []),
        ([[0.2], None], None),
    ],
)
def test_chat_evidence_uses_only_complete_recorded_sequences(sequences, expected):
    chunks = [
        SimpleNamespace(
            frame_times=[99.0], vlm_model_output=SimpleNamespace(submitted_frame_times=times)
        )
        for times in sequences
    ]
    evidence = chat_frame_evidence(chunks)
    assert evidence == (
        {}
        if expected is None
        else {
            "frame_times": expected,
            "frame_time_origin": "submitted_media_pts",
        }
    )
    assert all(chunk.frame_times == [99.0] for chunk in chunks)


@pytest.mark.parametrize(
    "kind,times",
    [
        ("media", [0.2, 1.2]),
        ("media", []),
        ("media", None),
        ("text", None),
        ("warning", None),
    ],
)
def test_actual_chat_handlers_preserve_response_shape(monkeypatch, kind, times):
    # Compile the real handlers/helpers; replace only the unavailable GPU workers.
    tree = ast.parse((SOURCE / "server/rtvi_vlm_server.py").read_text())
    names = {
        "chat_completions",
        "_handle_text_only_chat",
        "_build_chat_assistant_message",
        "_combine_reasoning_descriptions",
        "_build_chat_content_with_think_tags",
    }
    nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    for node in nodes:
        node.decorator_list = []
    namespace = {
        "asyncio": asyncio,
        "json": json,
        "os": os,
        "time": time,
        "uuid4": uuid4,
        "UUID": UUID,
        "logger": logger,
        "ServiceException": ServiceException,
        "JSONResponse": JSONResponse,
        "ChatCompletionChoice": ChatCompletionChoice,
        "ChatCompletionResponse": ChatCompletionResponse,
        "ChatCompletionUsage": ChatCompletionUsage,
        "ChatMessage": ChatMessage,
        "chat_frame_evidence": chat_frame_evidence,
        "forwarded_headers": forwarded_headers,
        "_create_vlm_query": lambda values: VlmQuery(**values),
        "_prompt_requests_reasoning": lambda request: False,
    }
    module = ast.Module(
        body=[
            ast.ImportFrom(module="__future__", names=[ast.alias(name="annotations")], level=0),
            *nodes,
        ],
        type_ignores=[],
    )
    exec(  # noqa: S102 - compile repository handlers without GPU-only server imports.
        compile(ast.fix_missing_locations(module), "actual chat response handlers", "exec"),
        namespace,
    )
    stream_module = ModuleType("server.rtvi_stream_handler")
    stream_module.RequestInfo = SimpleNamespace(Status=SimpleNamespace(FAILED="failed"))
    monkeypatch.setitem(sys.modules, "server.rtvi_stream_handler", stream_module)
    output = SimpleNamespace(
        output="answer",
        reasoning_description="",
        input_tokens=1,
        output_tokens=1,
        submitted_frame_times=times,
    )
    result = SimpleNamespace(error=None, vlm_model_output=output, frame_times=[99.0])

    def enqueue(**kwargs):
        kwargs["on_chunk_result"](result)

    async def process(*args, **kwargs):
        return "request-1", SimpleNamespace(is_live=False), []

    async def cleanup(*args):
        pass

    server = SimpleNamespace(
        _asset_manager=SimpleNamespace(get_asset=lambda asset: SimpleNamespace(is_live=False)),
        _async_executor=None,
        _process_vlm_request=process,
        _cleanup_temporary_chat_assets=cleanup,
        _stream_handler=SimpleNamespace(
            get_models_info=lambda: SimpleNamespace(id="test-model"),
            _vlm_pipeline=SimpleNamespace(enqueue_vlm_text_chunk=enqueue),
            wait_for_request_done=lambda request_id: None,
            get_response=lambda request_id: (
                SimpleNamespace(status="completed", queue_time=1),
                [result],
            ),
        ),
    )
    server._handle_text_only_chat = lambda *args, **kwargs: namespace["_handle_text_only_chat"](
        server, *args, **kwargs
    )
    namespace["self"] = server
    app = FastAPI()

    @app.post("/v1/chat/completions", response_model=None)
    async def dispatch(body: ChatCompletionRequest, request: Request):
        return await namespace["chat_completions"](body, request)

    body = {"model": "test-model", "messages": [{"role": "user", "content": "What?"}]}
    if kind == "media":
        body["id"] = "00000000-0000-0000-0000-000000000001"
    elif kind == "warning":
        monkeypatch.setenv("VLM_MAX_MODEL_LEN", "256")
        body["max_tokens"] = 16
        body["messages"] = [
            {"role": "user", "content": "old " * 1000},
            {"role": "assistant", "content": "previous"},
            {"role": "user", "content": "What?"},
        ]
    with TestClient(app) as client:
        response = client.post("/v1/chat/completions", json=body)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert "frame_count" not in payload
    assert "reasoning_description" in payload["choices"][0]["message"]
    assert payload["choices"][0]["message"]["reasoning_description"] is None
    assert payload["choices"][0]["message"]["content"] == "answer"
    if kind == "media" and times is not None:
        assert payload["frame_times"] == times
        assert payload["frame_time_origin"] == "submitted_media_pts"
    else:
        assert "frame_times" not in payload
        assert "frame_time_origin" not in payload
    assert ("x-warning" in response.headers) == (kind == "warning")


def test_chat_model_has_no_ambiguous_frame_count():
    assert "frame_count" not in ChatCompletionResponse.model_fields
