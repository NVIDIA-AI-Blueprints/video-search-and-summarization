# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for ``vss vlm``.

The group is a thin client over the RT-VLM REST API, so what is worth pinning
is not the vision model's answer but the job shape around it: where the request
is sent, what media the VLM receives, and how a failed or timed-out call
reports itself.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from typing import Any

from click.testing import CliRunner
import httpx
import pytest

from vss_cli import config as config_mod
from vss_cli import memory as memory_mod
from vss_cli.exits import Exit
from vss_cli.vlm.group import VLM
from vss_cli.vlm.group import VlmInput
from vss_cli.vlm.group import VlmOptions
from vss_core.memory import InMemoryStore
from vss_core.memory import MemoryService

if TYPE_CHECKING:
    from pathlib import Path

BASE_URL = "http://h:7777"


# --------------------------------------------------------------------------
# fixtures and doubles
# --------------------------------------------------------------------------


def _deployment(
    *,
    rt_vlm_models: list[str] | None = None,
    vlm: config_mod.VlmConfig | None = None,
) -> config_mod.Deployment:
    models = rt_vlm_models if rt_vlm_models is not None else ["cosmos-reason1-7b"]
    return config_mod.Deployment(
        base_url=BASE_URL,
        services={
            "rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=models),
            "vst": config_mod.Service(url=f"{BASE_URL}/vst"),
            "elasticsearch": config_mod.Service(url=f"{BASE_URL}/elasticsearch"),
        },
        memory=config_mod.MemoryConfig(),
        vlm=vlm,
    )


@pytest.fixture
def configured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> config_mod.Deployment:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    deployment = _deployment()
    config_mod.save(deployment)
    return deployment


def _completion(answer: str = "I see a forklift in aisle 3.") -> dict[str, Any]:
    return {
        "id": "cmpl-abc123",
        "object": "chat.completion",
        "model": "cosmos-reason1-7b",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
    }


def _fake_post(response: Any) -> Any:
    """Return a callable that patches httpx.post with a fixed response."""
    if isinstance(response, Exception):

        def _raise(*_args: Any, **_kwargs: Any) -> httpx.Response:
            raise response

        return _raise

    def _return(*_args: Any, **_kwargs: Any) -> httpx.Response:
        return response

    return _return


def _in_memory(deployment: config_mod.Deployment) -> memory_mod.Memory:
    store = InMemoryStore()
    index = deployment.memory.index if deployment.memory else "vss-memory"
    return memory_mod.Memory(MemoryService(store), index=index)


def _simulate_vllm_video_boundary(
    request: dict[str, Any],
    *,
    loader_kind: str = "uniform",
    total_frames: int = 600,
    source_fps: float = 30,
) -> tuple[int, bool, bool]:
    """Apply vLLM v0.28's video loader limits and the Qwen sampling handoff contract.

    vllm/multimodal/video.py ``compute_frames_index_to_sample``: the uniform
    loader caps with ``num_frames`` and rate-limits with ``fps``; the
    ``qwen3_vl`` loader ignores ``num_frames``, samples at ``fps`` (default 2)
    and clamps to ``[min_frames=4, max_frames=768]``. A request without
    ``num_frames`` gets ``VideoMediaIO``'s default of 32
    (vllm/multimodal/media/video.py), and ``-1`` means no cap.
    """
    loader = request.get("media_io_kwargs", {}).get("video", {})
    duration = total_frames / source_fps
    selected_frames = total_frames

    if loader_kind == "qwen3_vl":
        wanted = int(duration * loader.get("fps", 2))
        selected_frames = min(max(wanted, 4), loader.get("max_frames", 768), total_frames)
    else:
        num_frames = loader.get("num_frames", 32)
        if num_frames > 0:
            selected_frames = min(selected_frames, num_frames)

        fps = loader.get("fps", -1)
        if fps > 0:
            selected_frames = min(selected_frames, max(1, int(duration * fps)))

    loader_do_sample_frames = selected_frames == total_frames
    processor_do_sample_frames = request.get("mm_processor_kwargs", {}).get(
        "do_sample_frames",
        loader_do_sample_frames,
    )
    return selected_frames, loader_do_sample_frames, processor_do_sample_frames


# --------------------------------------------------------------------------
# input model validation
# --------------------------------------------------------------------------


def test_vlm_input_requires_exactly_one_source() -> None:
    with pytest.raises(Exception, match="exactly one"):
        VlmInput(prompt="What do you see?")

    with pytest.raises(Exception, match="exactly one"):
        VlmInput(prompt="What?", sensor="cam1", media_url="http://h/clip.mp4")

    with pytest.raises(Exception, match="exactly one"):
        VlmInput(prompt="What?", sensor="cam1", file="/tmp/v.mp4")

    with pytest.raises(Exception, match="exactly one"):
        VlmInput(prompt="What?", media_url="http://h/v.mp4", file="/tmp/v.mp4")


def test_vlm_input_start_end_require_sensor() -> None:
    with pytest.raises(Exception, match="start-time"):
        VlmInput(prompt="What?", media_url="http://h/clip.mp4", start_time="2025-01-01T00:00:00Z")


def test_vlm_input_valid_sensor_path() -> None:
    inp = VlmInput(prompt="What?", sensor="cam1", start_time="2025-01-01T00:00:00Z", end_time="2025-01-01T00:00:30Z")
    assert inp.sensor == "cam1"
    assert inp.start_time == "2025-01-01T00:00:00Z"


def test_vlm_input_valid_url_path() -> None:
    inp = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    assert inp.media_url == "http://h/clip.mp4"
    assert inp.sensor is None


def test_vlm_input_valid_file_path() -> None:
    inp = VlmInput(prompt="What?", file="/home/user/video.mp4")
    assert inp.file == "/home/user/video.mp4"
    assert inp.sensor is None
    assert inp.media_url is None


def test_intent_defaults_to_qa() -> None:
    inp = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    assert inp.intent == "qa"


def test_vlm_options_defaults() -> None:
    opts = VlmOptions()
    assert opts.no_persist is False
    assert opts.use_base64 is False


# --------------------------------------------------------------------------
# happy path: --media-url
# --------------------------------------------------------------------------


def test_run_media_url_persists_answer(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = "I see a person carrying a box."
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion(answer))))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured, memory=_in_memory(configured))
    group = VlmGroup()
    inputs = VlmInput(prompt="What is happening?", media_url="http://h/clip.mp4", intent="qa")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.SUCCESS
    assert result.body["answer"] == answer
    assert result.body["persisted"] is True
    assert result.body["intent"] == "qa"
    assert result.job_id.startswith("vlm-")


def test_run_no_persist_skips_memory(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion())))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.SUCCESS
    assert result.body["persisted"] is False


def test_run_returns_answer_when_configured_memory_backend_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = "The worker is wearing a hard hat and high-visibility vest."
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion(answer))))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = config_mod.Deployment(
        base_url=BASE_URL,
        services={"rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=["cosmos-reason1-7b"])},
        memory=config_mod.MemoryConfig(),
    )
    result = VlmGroup().run(
        "",
        VlmInput(prompt="Is the worker wearing PPE?", media_url="http://h/clip.mp4"),
        Context(deployment=deployment),
    )

    assert result.exit == Exit.PARTIAL
    assert result.body["status"] == "completed"
    assert result.body["answer"] == answer
    assert result.body["persisted"] is False
    assert "records no Elasticsearch" in result.body["persist_error"]
    assert result.extra["marker"]["persisted"] is False


def test_run_request_carries_video_url(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(url: str, *, json: Any, **_kwargs: Any) -> httpx.Response:
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    media = "http://vios/clip.mp4"
    inputs = VlmInput(prompt="Count the people.", media_url=media, model="my-vlm")
    group.run("", inputs, ctx)

    assert captured["url"].endswith("/v1/chat/completions")
    payload = captured["json"]
    assert payload["model"] == "my-vlm"
    content = payload["messages"][0]["content"]
    video_parts = [c for c in content if c.get("type") == "video_url"]
    assert video_parts[0]["video_url"]["url"] == media


def test_run_model_defaults_from_deployment(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["model"] = json["model"]
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    group.run("", inputs, ctx)

    assert captured["model"] == "cosmos-reason1-7b"


# --------------------------------------------------------------------------
# failure paths
# --------------------------------------------------------------------------


def test_run_timeout_returns_timeout_exit(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.TimeoutException("timed out")))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4", timeout=10)
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.TIMEOUT
    assert result.body["status"] == "timeout"
    assert result.job_id.startswith("vlm-")


def test_run_5xx_returns_backend_unreachable(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(503, text="Service Unavailable")))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE
    assert result.body["status"] == "failed"


def test_run_4xx_returns_invalid_input(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(400, text="Bad Request")))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.INVALID_INPUT


def test_run_network_error_returns_backend_unreachable(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.ConnectError("refused")))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE


# --------------------------------------------------------------------------
# CLI surface
# --------------------------------------------------------------------------


def test_cli_help_shows_required_flags() -> None:
    runner = CliRunner()
    result = runner.invoke(VLM.cli(), ["run", "--help"])
    assert result.exit_code == 0
    assert "--prompt" in result.output
    assert "--sensor" in result.output
    assert "--media-url" in result.output
    assert "--file" in result.output
    assert "--intent" in result.output
    assert "--no-persist" in result.output
    assert "--use-base64" in result.output
    assert "--max-frames" in result.output
    assert "--total-pixels" in result.output
    assert "--num-frames" not in result.output
    assert "--enable-reasoning" in result.output
    assert "--disable-reasoning" in result.output
    assert "--no-enable-reasoning" not in result.output
    assert "--backend" not in result.output


def test_cli_disable_reasoning_sends_false(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    result = CliRunner().invoke(
        VLM.cli(),
        [
            "run",
            "--prompt",
            "What?",
            "--media-url",
            "http://h/clip.mp4",
            "--disable-reasoning",
            "--no-persist",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["json"]["enable_reasoning"] is False


def test_cli_mutually_exclusive_sensor_url(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)
    runner = CliRunner()
    result = runner.invoke(VLM.cli(), ["run", "--prompt", "What?", "--sensor", "cam1", "--media-url", "http://x/v.mp4"])
    assert result.exit_code == Exit.INVALID_INPUT


def test_cli_missing_media_source(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)
    runner = CliRunner()
    result = runner.invoke(VLM.cli(), ["run", "--prompt", "What?"])
    assert result.exit_code == Exit.INVALID_INPUT


def test_cli_run_success(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    answer = "Nothing unusual."
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion(answer))))

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What do you see?", "--media-url", "http://h/clip.mp4", "--no-persist"],
    )
    assert result.exit_code == 0, result.output
    # The framework emits the body then a completion marker on separate lines.
    lines = result.output.splitlines()
    body = json.loads(lines[0])
    assert body["answer"] == answer
    assert body["status"] == "completed"
    assert body["persisted"] is False
    marker = json.loads(lines[1])
    assert marker["event"] == "vss_job_completed"
    assert marker["status"] == "completed"
    assert marker["persisted"] is False


def test_cli_intent_stored_in_body(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion())))

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "Report?", "--media-url", "http://h/clip.mp4", "--intent", "report", "--no-persist"],
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.output.splitlines()[0])
    assert body.get("intent") == "report"


def test_run_request_carries_max_frames(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4", max_frames=16)
    group.run("", inputs, ctx)

    assert captured["json"]["media_io_kwargs"] == {"video": {"num_frames": 16}}
    assert "num_frames_per_second_or_fixed_frames_chunk" not in captured["json"]
    assert "use_fps_for_chunking" not in captured["json"]


def test_run_request_carries_fps(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", fps=0.5), ctx)

    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 0.5}}


def test_run_request_carries_vlm_controls(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, timeout: float, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        captured["timeout"] = timeout
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(
            prompt="What?",
            media_url="http://h/clip.mp4",
            timeout=600,
            temperature=0,
            max_tokens=8192,
            seed=1,
            enable_reasoning=False,
            chunk_duration=0,
            fps=4,
            max_frames=64,
            total_pixels=16777216,
        ),
        ctx,
    )

    assert captured["timeout"] == 600
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["seed"] == 1
    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4}}
    assert captured["json"]["mm_processor_kwargs"] == {
        "size": {
            "shortest_edge": 131072,
            "longest_edge": 16777216,
        }
    }


def test_standalone_vllm_translates_vlm_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, timeout: float, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        captured["timeout"] = timeout
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(backend="vllm"))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(
            prompt="What?",
            media_url="http://h/clip.mp4",
            timeout=600,
            temperature=0,
            max_tokens=8192,
            seed=1,
            enable_reasoning=False,
            chunk_duration=0,
            fps=4,
            max_frames=64,
            total_pixels=16777216,
        ),
        ctx,
    )

    assert captured["timeout"] == 600
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["seed"] == 1
    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4, "num_frames": 64, "max_frames": 64}}
    assert captured["json"]["mm_processor_kwargs"] == {
        "do_sample_frames": False,
        "size": {
            "shortest_edge": 131072,
            "longest_edge": 16777216,
        },
    }
    assert "enable_reasoning" not in captured["json"]
    assert "chunk_duration" not in captured["json"]
    assert "use_fps_for_chunking" not in captured["json"]


def test_cosmos_reason_nim_delegates_to_rt_vlm_with_alpha_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kwargs: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(backend="cosmos_reason_nim"))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    with caplog.at_level("WARNING", logger="vss_cli.vlm.group"):
        VlmGroup().run(
            "",
            VlmInput(
                prompt="What?",
                media_url="http://h/clip.mp4",
                enable_reasoning=False,
                chunk_duration=0,
                fps=4,
            ),
            ctx,
        )

    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4}}
    assert "Cosmos Reason NIM backend support is alpha" in caplog.text
    assert "pending refinement" in caplog.text


@pytest.mark.parametrize(
    ("max_frames", "expected_video", "expected_processor"),
    [
        (16, {"num_frames": 16, "max_frames": 16}, {"do_sample_frames": False}),
        (None, None, None),
    ],
)
def test_standalone_vllm_sends_max_frames_or_leaves_sampling_to_server(
    monkeypatch: pytest.MonkeyPatch,
    max_frames: int | None,
    expected_video: dict[str, int] | None,
    expected_processor: dict[str, bool] | None,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kwargs: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(backend="vllm"))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}

    VlmGroup().run(
        "",
        VlmInput(
            prompt="What?",
            media_url="http://h/clip.mp4",
            max_frames=max_frames,
        ),
        ctx,
    )

    assert captured["json"].get("media_io_kwargs") == (None if expected_video is None else {"video": expected_video})
    assert captured["json"].get("mm_processor_kwargs") == expected_processor


def test_configured_vlm_policy_applies_all_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, timeout: float, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        captured["timeout"] = timeout
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(
        vlm=config_mod.VlmConfig(
            timeout=600,
            temperature=0,
            max_tokens=8192,
            seed=1,
            enable_reasoning=False,
            chunk_duration=0,
            fps=4,
            max_frames=64,
            total_pixels=16777216,
            locked=True,
        )
    )
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4"), ctx)

    assert captured["timeout"] == 600
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["seed"] == 1
    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4}}
    assert captured["json"]["mm_processor_kwargs"] == {
        "size": {
            "shortest_edge": 131072,
            "longest_edge": 16777216,
        }
    }


def test_cli_run_uses_locked_policy_without_per_call_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, timeout: float, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        captured["timeout"] = timeout
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(
        _deployment(
            vlm=config_mod.VlmConfig(
                timeout=600,
                temperature=0,
                max_tokens=8192,
                seed=1,
                enable_reasoning=False,
                chunk_duration=0,
                fps=4,
                locked=True,
            )
        )
    )

    result = CliRunner().invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--media-url", "http://h/clip.mp4", "--no-persist"],
    )

    assert result.exit_code == 0, result.output
    assert captured["timeout"] == 600
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["seed"] == 1
    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4}}


def test_locked_vlm_policy_rejects_conflicting_override() -> None:
    from vss_cli.group import Context
    from vss_cli.group import InvalidInput
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(temperature=0, locked=True))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}

    with pytest.raises(InvalidInput, match="--temperature is locked to 0"):
        VlmGroup().run(
            "",
            VlmInput(prompt="What?", media_url="http://h/clip.mp4", temperature=0.5),
            ctx,
        )


def test_locked_config_overrides_environment_and_rejects_explicit_run_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vss_cli.group import Context
    from vss_cli.group import InvalidInput
    from vss_cli.vlm.group import VlmGroup

    monkeypatch.setenv("VSS_VLM_TEMPERATURE", "0.5")
    deployment = _deployment(vlm=config_mod.VlmConfig(temperature=0, locked=True))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}

    with pytest.raises(InvalidInput, match="--temperature is locked to 0"):
        VlmGroup().run(
            "",
            VlmInput(prompt="What?", media_url="http://h/clip.mp4", temperature=0.5),
            ctx,
        )


def test_explicit_run_argument_overrides_environment_when_unlocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kwargs: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    monkeypatch.setenv("VSS_VLM_TEMPERATURE", "0")

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment())
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(prompt="What?", media_url="http://h/clip.mp4", temperature=0.5),
        ctx,
    )

    assert captured["json"]["temperature"] == 0.5


def test_environment_policy_applies_without_persisted_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, timeout: float, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        captured["timeout"] = timeout
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    monkeypatch.setenv("VSS_VLM_TIMEOUT", "600")
    monkeypatch.setenv("VSS_VLM_TEMPERATURE", "0")
    monkeypatch.setenv("VSS_VLM_MAX_TOKENS", "8192")
    monkeypatch.setenv("VSS_VLM_SEED", "1")
    monkeypatch.setenv("VSS_VLM_ENABLE_REASONING", "false")
    monkeypatch.setenv("VSS_VLM_CHUNK_DURATION", "0")
    monkeypatch.setenv("VSS_VLM_FPS", "4")
    monkeypatch.setenv("VSS_VLM_MAX_FRAMES", "64")
    monkeypatch.setenv("VSS_VLM_TOTAL_PIXELS", "16777216")

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment())
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4"), ctx)

    assert captured["timeout"] == 600
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 8192
    assert captured["json"]["seed"] == 1
    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4.0}}
    assert captured["json"]["mm_processor_kwargs"] == {
        "size": {
            "shortest_edge": 131072,
            "longest_edge": 16777216,
        }
    }


def test_persisted_backend_overrides_environment_default(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    monkeypatch.setenv(config_mod.VLM_ENV["backend"], "vllm")
    monkeypatch.setenv(config_mod.VLM_ENV["fps"], "4")

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment(vlm=config_mod.VlmConfig(backend="rt_vlm")))
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4"), ctx)

    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4.0}}
    assert "mm_processor_kwargs" not in captured["json"]
    assert "chat_template_kwargs" not in captured["json"]


def test_locked_total_pixels_policy_rejects_conflicting_override() -> None:
    from vss_cli.group import Context
    from vss_cli.group import InvalidInput
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(total_pixels=16777216, locked=True))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}

    with pytest.raises(InvalidInput, match="--total-pixels is locked to 16777216"):
        VlmGroup().run(
            "",
            VlmInput(prompt="What?", media_url="http://h/clip.mp4", total_pixels=8000000),
            ctx,
        )


def test_total_pixels_below_the_floor_lowers_the_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment())
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", total_pixels=65536), ctx)

    assert captured["json"]["mm_processor_kwargs"] == {"size": {"shortest_edge": 65536, "longest_edge": 65536}}


def test_unlocked_vlm_policy_allows_override(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(temperature=0, locked=False))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(prompt="What?", media_url="http://h/clip.mp4", temperature=0.5),
        ctx,
    )

    assert captured["json"]["temperature"] == 0.5


def test_rt_vlm_with_fps_drops_max_frames_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(fps=4, locked=True))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    with caplog.at_level("WARNING", logger="vss_cli.vlm.group"):
        VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", max_frames=16), ctx)

    # RT-VLM answers HTTP 400 to fps together with num_frames.
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4}}
    assert "max_frames 16 not sent" in caplog.text


def test_run_request_preserves_fps_on_long_sensor_window(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    monkeypatch.setattr(
        "vss_cli.vlm.group._resolve_vios_clip",
        lambda *_args, **_kwargs: ("http://vios/clip.mp4", "2025-01-01T00:00:00Z", "2025-01-01T00:02:00Z"),
    )

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(
            prompt="What?",
            sensor="cam1",
            start_time="2025-01-01T00:00:00Z",
            end_time="2025-01-01T00:02:00Z",
            fps=2.0,
        ),
        ctx,
    )

    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 2.0}}


def test_fps_and_max_frames_combine() -> None:
    inputs = VlmInput(prompt="What?", media_url="http://h/clip.mp4", max_frames=16, fps=1.0)

    assert (inputs.fps, inputs.max_frames) == (1.0, 16)


def test_run_request_without_sampling_leaves_it_to_the_server(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)
    for field_name in config_mod.VLM_SAMPLING_FIELDS:
        monkeypatch.delenv(config_mod.VLM_ENV[field_name], raising=False)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4"), ctx)

    for field_name in (
        "media_io_kwargs",
        "mm_processor_kwargs",
        "num_frames_per_second_or_fixed_frames_chunk",
        "use_fps_for_chunking",
    ):
        assert field_name not in captured["json"]


def test_use_base64_with_sensor_is_invalid(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--use-base64 combined with --sensor must be rejected before VIOS resolution."""
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--sensor", "cam1", "--use-base64"],
    )
    assert result.exit_code == Exit.INVALID_INPUT


def test_run_file_source_uses_base64(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--file implies base64 encoding; payload must carry data: URI."""
    import json as _json

    video_bytes = b"\x00\x01\x02video"
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(video_bytes)

    captured: dict[str, Any] = {}

    def _capture(
        _url: str, *, content: Any = None, headers: Any = None, json: Any = None, **_kw: Any
    ) -> httpx.Response:
        if content is not None:
            captured["json"] = _json.loads(b"".join(content))
        else:
            captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=configured)
    ctx.extra = {"no_persist": True}
    group = VlmGroup()
    inputs = VlmInput(
        prompt="What?",
        file=str(video_file),
        seed=1,
        enable_reasoning=False,
        chunk_duration=0,
    )
    group.run("", inputs, ctx)

    content = captured["json"]["messages"][0]["content"]
    video_part = next(c for c in content if c.get("type") == "video_url")
    assert video_part["video_url"]["url"].startswith("data:video/mp4;base64,")
    assert captured["json"]["seed"] == 1
    assert captured["json"]["enable_reasoning"] is False
    assert captured["json"]["chunk_duration"] == 0


def test_standalone_vllm_base64_uses_backend_translation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import json as _json

    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"\x00\x01\x02video")
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, content: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = _json.loads(b"".join(content))
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    deployment = _deployment(vlm=config_mod.VlmConfig(backend="vllm"))
    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    VlmGroup().run(
        "",
        VlmInput(
            prompt="What?",
            file=str(video_file),
            enable_reasoning=False,
            chunk_duration=0,
            fps=4,
            max_frames=64,
            total_pixels=16777216,
        ),
        ctx,
    )

    assert captured["json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert captured["json"]["media_io_kwargs"] == {"video": {"fps": 4, "num_frames": 64, "max_frames": 64}}
    assert captured["json"]["mm_processor_kwargs"] == {
        "do_sample_frames": False,
        "size": {
            "shortest_edge": 131072,
            "longest_edge": 16777216,
        },
    }
    assert "enable_reasoning" not in captured["json"]
    assert "chunk_duration" not in captured["json"]
    assert "use_fps_for_chunking" not in captured["json"]


@pytest.mark.parametrize("loader_kind", ["uniform", "qwen3_vl"])
@pytest.mark.parametrize("source_kind", ["url", "base64"])
@pytest.mark.parametrize(
    ("sampling", "expected_frames"),
    [
        ({"fps": 4}, 80),
        ({"max_frames": 30}, 30),
        ({"fps": 4, "max_frames": 30}, 30),
    ],
)
def test_standalone_vllm_loader_owns_sampling_before_qwen(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    source_kind: str,
    loader_kind: str,
    sampling: dict[str, Any],
    expected_frames: int,
) -> None:
    """Either vLLM loader must honour the cap, and Qwen must consume its selection unchanged."""
    captured: dict[str, Any] = {}
    json_loads = json.loads

    def _capture(
        _url: str,
        *,
        json: Any = None,
        content: Any = None,
        **_kwargs: Any,
    ) -> httpx.Response:
        captured["json"] = json if json is not None else json_loads(b"".join(content))
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    source: dict[str, Any]
    if source_kind == "url":
        source = {"media_url": "http://h/20-second-clip.mp4"}
    else:
        video_file = tmp_path / "20-second-clip.mp4"
        video_file.write_bytes(b"video")
        source = {"file": str(video_file)}

    ctx = Context(deployment=_deployment(vlm=config_mod.VlmConfig(backend="vllm")))
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", **source, **sampling), ctx)

    selected, loader_resamples, processor_resamples = _simulate_vllm_video_boundary(
        captured["json"], loader_kind=loader_kind
    )
    assert selected == expected_frames
    assert loader_resamples is False
    assert processor_resamples is False


def test_run_file_not_found_exits_invalid_input(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A nonexistent --file path must exit INVALID_INPUT (2), not ERROR (1)."""
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--file", "/no/such/file.mp4", "--no-persist"],
    )
    assert result.exit_code == Exit.INVALID_INPUT


def test_vios_backend_error_exits_backend_unreachable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """VSTError (BackendUnreachableError subclass) must produce exit code 3."""
    from vss_cli.vlm import group as vlm_group_mod
    from vss_core._foundation.errors import BackendUnreachableError

    def _raise_backend(*_args: Any, **_kwargs: Any) -> None:
        raise BackendUnreachableError("vst", "connection refused")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_backend)

    deployment = config_mod.Deployment(
        base_url=BASE_URL,
        services={
            "rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=["cosmos-reason1-7b"]),
            "vst": config_mod.Service(url=f"{BASE_URL}/vst"),
        },
        memory=config_mod.MemoryConfig(),
    )
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(deployment)

    runner = CliRunner()
    result = runner.invoke(VLM.cli(), ["run", "--prompt", "What?", "--sensor", "cam1", "--no-persist"])
    assert result.exit_code == int(Exit.BACKEND_UNREACHABLE)


def test_vios_resolution_failure_writes_terminal_record(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When VIOS clip resolution fails on a persist-enabled call, a terminal record must
    be written so vss vlm get/list can report the failure. The exception still propagates
    (guarded() maps it to the right exit code), but persistence must not be skipped."""
    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup
    from vss_core._foundation.errors import BackendUnreachableError

    def _raise_backend(*_args: Any, **_kwargs: Any) -> None:
        raise BackendUnreachableError("vst", "connection refused")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_backend)

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()

    result = group.run("", VlmInput(prompt="What?", sensor="cam1"), ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE
    assert result.body["status"] == "failed"
    assert result.extra["marker"]["status"] == "failed"
    # Memory is enabled and the record lands, so the marker must say so.
    assert result.extra["marker"]["persisted"] is True

    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record written on VIOS resolution failure"
    assert jobs[-1].job.status == "failed", f"terminal record status: {jobs[-1].job.status}"


def test_sampling_in_model_params(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sampling values must be persisted in model_params in the memory record."""
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion())))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    inputs = VlmInput(
        prompt="What?",
        media_url="http://h/clip.mp4",
        fps=2,
        max_frames=12,
        total_pixels=4194304,
    )
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.SUCCESS
    records = store.service.list_jobs()
    assert records
    params = records[0].input.params
    assert params is not None
    assert (params["fps"], params["max_frames"], params["total_pixels"]) == (2, 12, 4194304)
    assert "num_frames" not in params


def test_vlm_controls_in_model_params(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion())))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    inputs = VlmInput(
        prompt="What?",
        media_url="http://h/clip.mp4",
        seed=1,
        enable_reasoning=False,
        chunk_duration=0,
    )
    result = VlmGroup().run("", inputs, ctx)

    assert result.exit == Exit.SUCCESS
    params = store.service.list_jobs()[0].input.params
    assert params is not None
    assert params["seed"] == 1
    assert params["enable_reasoning"] is False
    assert params["chunk_duration"] == 0


def test_sensor_path_uses_resolved_window_bounds(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Memory record must store the bounds VIOS actually served, not the raw CLI inputs."""
    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup

    resolved_url = "http://vios/clip.mp4"
    resolved_start = "2025-01-01T00:00:00Z"
    resolved_end = "2025-01-01T00:00:30Z"

    monkeypatch.setattr(
        vlm_group_mod,
        "_resolve_vios_clip",
        lambda *_args, **_kwargs: (resolved_url, resolved_start, resolved_end),
    )
    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion("ok"))))

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    # Supply only --start-time; VIOS fills in the end bound.
    inputs = VlmInput(prompt="What?", sensor="cam1", start_time="2025-01-01T00:00:05Z")
    result = group.run("", inputs, ctx)

    assert result.exit == Exit.SUCCESS
    records = store.service.list_jobs()
    assert records, "expected one persisted record"
    rec = records[0]
    assert rec.input.window is not None
    assert rec.input.window.start.timestamp.isoformat().startswith("2025-01-01T00:00:00")
    assert rec.input.window.end is not None
    assert rec.input.window.end.timestamp.isoformat().startswith("2025-01-01T00:00:30")


def _assert_no_local_path_in_record(records: list[Any], label: str) -> None:
    assert records, f"expected one persisted record ({label})"
    rec = records[0]
    assert rec.output.handles is None, f"{label}: local path must not appear in output handles"
    assert rec.input.params is None or "media_url" not in (rec.input.params or {}), (
        f"{label}: local path must not appear in input.params.media_url"
    )


def test_run_file_source_does_not_persist_local_path(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Local paths must not be stored in memory for --file or --media-url+--use-base64."""
    video_file = tmp_path / "clip.mp4"
    video_file.write_bytes(b"\x00\x01\x02video")

    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion("looks good"))))

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    # Case 1: --file
    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", file=str(video_file)), ctx)
    assert result.exit == Exit.SUCCESS
    _assert_no_local_path_in_record(store.service.list_jobs(), "--file")

    # Case 2: --media-url <local-path> --use-base64 (backward-compat path)
    store2 = _in_memory(configured)
    ctx2 = Context(deployment=configured, memory=store2)
    ctx2.extra = {"use_base64": True}
    group2 = VlmGroup()
    result2 = group2.run("", VlmInput(prompt="What?", media_url=str(video_file)), ctx2)
    assert result2.exit == Exit.SUCCESS
    _assert_no_local_path_in_record(store2.service.list_jobs(), "--media-url+--use-base64")


def test_sensor_loopback_url_streams_to_tempfile_and_uses_base64(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When VIOS resolves --sensor to a loopback URL, the CLI must stream it to a temp
    file (no double-materialisation of raw bytes) and send the clip inline as base64."""
    import base64 as _b64
    import contextlib

    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup

    clip_bytes = b"\x00\x01\x02loopback-clip"
    loopback_url = "http://localhost:30888/vst/api/v1/storage/file/abc/url"

    monkeypatch.setattr(
        vlm_group_mod,
        "_resolve_vios_clip",
        lambda *_a, **_kw: (loopback_url, None, None),
    )

    streamed_urls: list[str] = []
    vlm_captured: dict[str, Any] = {}

    @contextlib.contextmanager
    def _fake_stream(method: str, url: str, *, timeout: Any = None, **_kw: Any):
        streamed_urls.append(url)

        class _FakeStream:
            status_code = 200

            def raise_for_status(self) -> None:
                pass  # 200 — no-op

            def iter_bytes(self, chunk_size: int = 8192):
                yield clip_bytes

        yield _FakeStream()

    def _fake_vlm_post(
        url: str, *, content: Any = None, headers: Any = None, json: Any = None, **_kw: Any
    ) -> httpx.Response:
        import json as _json

        if content is not None:
            vlm_captured["json"] = _json.loads(b"".join(content))
        else:
            vlm_captured["json"] = json
        return httpx.Response(200, json=_completion("loopback works"))

    monkeypatch.setattr(httpx, "stream", _fake_stream)
    monkeypatch.setattr(httpx, "post", _fake_vlm_post)

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1"), ctx)

    assert result.exit == Exit.SUCCESS, f"expected SUCCESS, got {result.exit}: {result.body}"
    assert result.body.get("answer") == "loopback works"
    assert streamed_urls == [loopback_url], "expected exactly one stream call for the loopback clip"

    # The VLM request must carry a data: URI, not the loopback URL.
    video_part = vlm_captured["json"]["messages"][0]["content"][0]["video_url"]["url"]
    assert video_part.startswith("data:video/mp4;base64,"), f"expected base64 data URI, got {video_part[:60]!r}"
    assert _b64.b64decode(video_part.split(",", 1)[1]) == clip_bytes

    # The loopback URL must not be stored in the memory record.
    _assert_no_local_path_in_record(store.service.list_jobs(), "--sensor loopback fallback")


def test_sensor_loopback_clip_fetch_timeout_writes_terminal_record(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the loopback clip fetch times out, the CLI must write a terminal record and
    return Exit.TIMEOUT — it must NOT re-raise (leaving no record for persistence-enabled runs)."""
    import contextlib

    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup

    loopback_url = "http://localhost:30888/vst/api/v1/storage/file/abc/clip"

    monkeypatch.setattr(
        vlm_group_mod,
        "_resolve_vios_clip",
        lambda *_a, **_kw: (loopback_url, "2025-01-01T00:00:00Z", "2025-01-01T00:00:30Z"),
    )

    @contextlib.contextmanager
    def _timeout_stream(*_a: Any, **_kw: Any):
        raise httpx.TimeoutException("timed out")
        yield  # unreachable, but required to make this a generator

    monkeypatch.setattr(httpx, "stream", _timeout_stream)

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1", timeout=5), ctx)

    assert result.exit == Exit.TIMEOUT, f"expected TIMEOUT, got {result.exit}: {result.body}"
    assert result.body.get("status") == "timeout"

    # A terminal record must have been written to memory.
    jobs = store.service.list_jobs()
    assert jobs, "expected at least one memory record written on loopback clip-fetch timeout"
    assert jobs[-1].job.status == "timeout", f"terminal record status: {jobs[-1].job.status}"


def test_sensor_loopback_clip_http_error_writes_terminal_record(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the loopback VIOS clip fetch returns HTTP 5xx, the CLI must write a terminal
    record with status='failed' and return Exit.BACKEND_UNREACHABLE — NOT Exit.INVALID_INPUT."""
    import contextlib

    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup

    loopback_url = "http://localhost:30888/vst/api/v1/storage/file/abc/clip"

    monkeypatch.setattr(
        vlm_group_mod,
        "_resolve_vios_clip",
        lambda *_a, **_kw: (loopback_url, "2025-01-01T00:00:00Z", "2025-01-01T00:00:30Z"),
    )

    @contextlib.contextmanager
    def _error_stream(*_a: Any, **_kw: Any):
        resp = httpx.Response(503, text="Service Unavailable", request=httpx.Request("GET", loopback_url))
        resp.raise_for_status()
        yield resp  # unreachable, but required to make this a generator

    monkeypatch.setattr(httpx, "stream", _error_stream)

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1", timeout=5), ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE, f"expected BACKEND_UNREACHABLE, got {result.exit}: {result.body}"
    assert result.body.get("status") == "failed"

    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record written on loopback clip HTTP error"
    assert jobs[-1].job.status == "failed", f"terminal record status: {jobs[-1].job.status}"


def test_is_loopback_url() -> None:
    """_is_loopback_url matches CLI-only hosts and rejects VLM-routable hosts."""
    from vss_cli.vlm.group import _is_loopback_url

    assert _is_loopback_url("http://localhost:30888/vst/api/v1/storage/file/abc")
    assert _is_loopback_url("http://127.0.0.1:9000/clip.mp4")
    assert _is_loopback_url("http://127.1.2.3:8080/")
    assert _is_loopback_url("http://[::1]/clip.mp4")
    assert _is_loopback_url("http://host.openshell.internal:7777/vst/api/v1/storage/file/abc")
    assert not _is_loopback_url("http://10.86.83.113:30888/vst/api/v1/storage/file/abc")
    assert not _is_loopback_url("http://vst-host/clip.mp4")
    assert not _is_loopback_url("https://192.168.1.100:8080/clip.mp4")


def test_run_empty_answer_exits_backend_unreachable(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty or whitespace-only VLM answer must return BACKEND_UNREACHABLE with failed marker."""
    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    monkeypatch.setattr(httpx, "post", _fake_post(httpx.Response(200, json=_completion(""))))

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4"), ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE
    assert result.body["status"] == "failed"
    assert "empty" in result.body.get("error", "").lower()
    assert result.extra["marker"]["status"] == "failed"
    assert result.extra["marker"]["persisted"] is True


def test_vios_resolution_failure_returns_marker(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """CLI output for a VIOS resolution failure must include a body line and a vss_job_failed marker."""
    from vss_cli.vlm import group as vlm_group_mod
    from vss_core._foundation.errors import BackendUnreachableError

    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    def _raise_backend(*_args: Any, **_kwargs: Any) -> None:
        raise BackendUnreachableError("vst", "connection refused")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_backend)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--sensor", "cam1", "--no-persist"],
    )
    json_lines = [ln for ln in result.output.splitlines() if ln.strip().startswith("{")]
    assert len(json_lines) >= 2, f"expected body + marker JSON lines, got: {result.output!r}"
    body = json.loads(json_lines[0])
    assert body["status"] == "failed"
    marker = json.loads(json_lines[1])
    assert marker["event"] == "vss_job_failed"
    assert marker["status"] == "failed"
    assert marker["persisted"] is False


def test_vios_failure_with_malformed_timestamp_still_returns_marker(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When build_input raises (e.g. datetime.fromisoformat on a bad --start-time), the
    original VIOS error must still surface with the correct exit code and marker rather
    than being swallowed by the build_input exception."""
    from vss_cli.vlm import group as vlm_group_mod
    from vss_core.vios.client import VIOSNotFoundError

    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    def _raise_not_found(*_args: Any, **_kwargs: Any) -> None:
        raise VIOSNotFoundError("sensor 'bad-sensor' not found")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_not_found)

    # Simulate adapter.build_input raising on a malformed timestamp by patching it.
    from vss_cli.vlm import memory_adapter as mem_adapter_mod

    def _raise_on_build(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("invalid isoformat string: 'not-a-date'")

    monkeypatch.setattr(mem_adapter_mod.VlmAdapter, "build_input", _raise_on_build)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--sensor", "bad-sensor", "--start-time", "not-a-date", "--no-persist"],
    )
    json_lines = [ln for ln in result.output.splitlines() if ln.strip().startswith("{")]
    assert len(json_lines) >= 2, f"expected body + marker, got: {result.output!r}"
    body = json.loads(json_lines[0])
    assert body["status"] == "failed"
    marker = json.loads(json_lines[1])
    assert marker["event"] == "vss_job_failed"
    assert marker["status"] == "failed"
    assert marker["persisted"] is False
    assert result.exit_code == Exit.NOT_FOUND


def test_unreadable_file_returns_marker_not_bare_exit(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An unreadable --file is caught after the job id is minted, so it must report a
    body + marker with exit 2 rather than propagating to guarded() and exiting silently."""
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(configured)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--file", str(tmp_path / "missing.mp4"), "--no-persist"],
    )
    json_lines = [ln for ln in result.output.splitlines() if ln.strip().startswith("{")]
    assert len(json_lines) >= 2, f"expected body + marker, got: {result.output!r}"
    body = json.loads(json_lines[0])
    assert body["status"] == "failed"
    assert body["job_id"]
    marker = json.loads(json_lines[1])
    assert marker["event"] == "vss_job_failed"
    assert marker["status"] == "failed"
    assert marker["persisted"] is False
    assert result.exit_code == Exit.INVALID_INPUT


def test_sensor_without_vst_service_returns_marker(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """--sensor against a deployment with no vst service is a post-mint failure, so it
    must emit a body + marker with the configuration exit code, not a bare raise."""
    deployment = config_mod.Deployment(
        base_url=BASE_URL,
        services={"rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=["m"])},
        memory=config_mod.MemoryConfig(),
    )
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    config_mod.save(deployment)

    runner = CliRunner()
    result = runner.invoke(
        VLM.cli(),
        ["run", "--prompt", "What?", "--sensor", "cam1", "--no-persist"],
    )
    json_lines = [ln for ln in result.output.splitlines() if ln.strip().startswith("{")]
    assert len(json_lines) >= 2, f"expected body + marker, got: {result.output!r}"
    body = json.loads(json_lines[0])
    assert body["status"] == "failed"
    assert body["job_id"]
    marker = json.loads(json_lines[1])
    assert marker["event"] == "vss_job_failed"
    assert marker["persisted"] is False
    assert result.exit_code == Exit.CONFIGURATION


def test_vios_failure_with_malformed_timestamp_still_persists_record(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed --start-time makes build_input raise on the requested bounds. The
    terminal record must still be written (retried without the window) so the failed
    job stays retrievable through vss vlm get/list."""
    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm import memory_adapter as mem_adapter_mod
    from vss_cli.vlm.group import VlmGroup
    from vss_core.vios.client import VIOSNotFoundError

    def _raise_not_found(*_args: Any, **_kwargs: Any) -> None:
        raise VIOSNotFoundError("sensor 'cam1' not found")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_not_found)

    # Reject the malformed bound the way datetime.fromisoformat would, but accept
    # the retry that omits the window.
    real_build_input = mem_adapter_mod.VlmAdapter.build_input

    def _picky_build_input(**kwargs: Any) -> Any:
        if kwargs.get("start_time") == "not-a-date":
            raise ValueError("invalid isoformat string: 'not-a-date'")
        return real_build_input(**kwargs)

    monkeypatch.setattr(mem_adapter_mod.VlmAdapter, "build_input", staticmethod(_picky_build_input))

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1", start_time="not-a-date"), ctx)

    assert result.exit == Exit.NOT_FOUND
    assert result.body["status"] == "failed"
    # The record survived the malformed bound via the no-window retry.
    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record despite the malformed --start-time"
    assert jobs[-1].job.status == "failed"
    # ...and the marker says so rather than claiming the write was lost.
    assert result.extra["marker"]["persisted"] is True


def test_failure_marker_reports_persisted_true_when_record_written(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When memory is enabled and the terminal record is written, the marker must report
    persisted=true. Hardcoding false tells callers the job is gone when get/list has it."""
    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup
    from vss_core._foundation.errors import BackendUnreachableError

    def _raise_backend(*_args: Any, **_kwargs: Any) -> None:
        raise BackendUnreachableError("vst", "connection refused")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_backend)

    store = _in_memory(configured)
    ctx = Context(deployment=configured, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1"), ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE
    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record"
    assert result.extra["marker"]["persisted"] is True, "marker must not contradict memory"


def test_failure_marker_reports_persisted_false_without_memory(
    configured: config_mod.Deployment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With --no-persist there is no record, so the marker must still report false."""
    from vss_cli.group import Context
    from vss_cli.vlm import group as vlm_group_mod
    from vss_cli.vlm.group import VlmGroup
    from vss_core._foundation.errors import BackendUnreachableError

    def _raise_backend(*_args: Any, **_kwargs: Any) -> None:
        raise BackendUnreachableError("vst", "connection refused")

    monkeypatch.setattr(vlm_group_mod, "_resolve_vios_clip", _raise_backend)

    ctx = Context(deployment=configured, memory=None)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1"), ctx)

    assert result.exit == Exit.BACKEND_UNREACHABLE
    assert result.extra["marker"]["persisted"] is False


def test_sensor_without_vst_service_persists_terminal_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment exposing rt_vlm but not vst mints a job id, so the failure must be
    written to memory. Returning without persisting leaves `vss vlm get/list` unable to
    retrieve an invocation the CLI just reported as a failed job."""
    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    deployment = config_mod.Deployment(
        base_url=BASE_URL,
        services={"rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=["m"])},
        memory=config_mod.MemoryConfig(),
    )
    config_mod.save(deployment)

    store = _in_memory(deployment)
    ctx = Context(deployment=deployment, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1"), ctx)

    assert result.exit == Exit.CONFIGURATION
    assert result.body["status"] == "failed"

    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record when vst is missing from the deployment"
    assert jobs[-1].job.job_id == result.job_id
    assert jobs[-1].job.status == "failed"
    # ...and the marker must agree that the record is retrievable.
    assert result.extra["marker"]["persisted"] is True


def test_sensor_without_vst_persists_despite_malformed_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The missing-vst path must survive an unparseable --start-time the same way the
    VIOS path does: retry without the window so the record still lands."""
    from vss_cli.group import Context
    from vss_cli.vlm import memory_adapter as mem_adapter_mod
    from vss_cli.vlm.group import VlmGroup

    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path / "cfg"))
    deployment = config_mod.Deployment(
        base_url=BASE_URL,
        services={"rt_vlm": config_mod.Service(url=f"{BASE_URL}/rtvi-vlm", models=["m"])},
        memory=config_mod.MemoryConfig(),
    )
    config_mod.save(deployment)

    real_build_input = mem_adapter_mod.VlmAdapter.build_input

    def _picky_build_input(**kwargs: Any) -> Any:
        if kwargs.get("start_time") == "not-a-date":
            raise ValueError("invalid isoformat string: 'not-a-date'")
        return real_build_input(**kwargs)

    monkeypatch.setattr(mem_adapter_mod.VlmAdapter, "build_input", staticmethod(_picky_build_input))

    store = _in_memory(deployment)
    ctx = Context(deployment=deployment, memory=store)
    group = VlmGroup()
    result = group.run("", VlmInput(prompt="What?", sensor="cam1", start_time="not-a-date"), ctx)

    assert result.exit == Exit.CONFIGURATION
    jobs = store.service.list_jobs()
    assert jobs, "expected a terminal record despite the malformed --start-time"
    assert result.extra["marker"]["persisted"] is True


# --------------------------------------------------------------------------
# bare VLM endpoints (vLLM, NIM, Inference Hub) configured without an ingress
# --------------------------------------------------------------------------

DIRECT_URL = "https://inference-api.nvidia.com"


def _direct_deployment(
    *,
    models: list[str] | None = None,
    vlm: config_mod.VlmConfig | None = None,
) -> config_mod.Deployment:
    return config_mod.Deployment(
        base_url=DIRECT_URL,
        services={"rt_vlm": config_mod.Service(url=DIRECT_URL, models=models if models is not None else ["m"])},
        vlm=vlm,
    )


def _run_direct(
    monkeypatch: pytest.MonkeyPatch,
    deployment: config_mod.Deployment,
    inputs: VlmInput,
) -> tuple[Any, dict[str, Any]]:
    captured: dict[str, Any] = {}

    def _capture(url: str, *, json: Any, headers: dict[str, str], **_kw: Any) -> httpx.Response:
        captured.update(url=url, json=json, headers=headers)
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=deployment)
    ctx.extra = {"no_persist": True}
    return VlmGroup().run("", inputs, ctx), captured


def test_direct_endpoint_sends_the_api_key_as_a_bearer_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config_mod.VLM_API_KEY_ENV, "sk-test")
    monkeypatch.setenv("VSS_RELAY_RUN", "run-1")
    monkeypatch.setenv("VSS_RELAY_TRIAL", "trial_2")

    result, captured = _run_direct(
        monkeypatch, _direct_deployment(), VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    )

    assert result.exit == Exit.SUCCESS
    assert captured["url"] == f"{DIRECT_URL}/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["headers"]["X-Relay-Run"] == "run-1"
    assert captured["headers"]["X-Relay-Trial"] == "trial_2"


def test_no_authorization_header_without_an_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(config_mod.VLM_API_KEY_ENV, raising=False)

    _, captured = _run_direct(
        monkeypatch, _direct_deployment(), VlmInput(prompt="What?", media_url="http://h/clip.mp4")
    )

    assert "Authorization" not in captured["headers"]


def test_endpoint_listing_several_models_requires_a_choice(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(config_mod.ConfigError, match=r"lists 2 models .*vss configure vlm --model"):
        _run_direct(
            monkeypatch,
            _direct_deployment(models=["nvdev/a", "nvdev/b"]),
            VlmInput(prompt="What?", media_url="http://h/clip.mp4"),
        )


def test_configured_model_is_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    _, captured = _run_direct(
        monkeypatch,
        _direct_deployment(models=["nvdev/a", "nvdev/b"], vlm=config_mod.VlmConfig(model="nvdev/b")),
        VlmInput(prompt="What?", media_url="http://h/clip.mp4"),
    )

    assert captured["json"]["model"] == "nvdev/b"


def test_model_environment_variable_is_requested(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config_mod.VLM_ENV["model"], "nvdev/a")

    _, captured = _run_direct(
        monkeypatch,
        _direct_deployment(models=["nvdev/a", "nvdev/b"]),
        VlmInput(prompt="What?", media_url="http://h/clip.mp4"),
    )

    assert captured["json"]["model"] == "nvdev/a"


def test_openai_backend_sends_a_plain_chat_completion(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    inputs = VlmInput(
        prompt="What?",
        media_url="http://h/clip.mp4",
        fps=2,
        max_frames=8,
        total_pixels=16777216,
        enable_reasoning=False,
        max_tokens=64,
    )

    _, captured = _run_direct(monkeypatch, _direct_deployment(vlm=config_mod.VlmConfig(backend="openai")), inputs)

    request = captured["json"]
    assert set(request) == {"model", "messages", "max_tokens"}
    assert request["messages"][0]["content"][0] == {"type": "video_url", "video_url": {"url": "http://h/clip.mp4"}}
    assert "fps, max_frames, total_pixels, enable_reasoning not sent" in caplog.text


def test_openai_backend_rejects_positive_chunk_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    result, captured = _run_direct(
        monkeypatch,
        _direct_deployment(vlm=config_mod.VlmConfig(backend="openai")),
        VlmInput(prompt="What?", media_url="http://h/clip.mp4", chunk_duration=5),
    )

    assert result.exit == Exit.INVALID_INPUT
    assert "not supported by the openai backend" in result.body["error"]
    assert captured == {}


def test_sensor_on_a_bare_endpoint_fails_and_names_the_alternatives(monkeypatch: pytest.MonkeyPatch) -> None:
    result, captured = _run_direct(monkeypatch, _direct_deployment(), VlmInput(prompt="What?", sensor="cam-1"))

    assert result.exit == Exit.CONFIGURATION
    assert "is a bare VLM endpoint with no VIOS" in result.body["error"]
    assert "--use-base64" in result.body["error"]
    assert captured == {}


@pytest.mark.parametrize(
    ("backend", "sampling", "expected"),
    [
        # vLLM's VideoMediaIO would otherwise hand the uniform loader num_frames=32.
        ("vllm", {"fps": 4}, {"fps": 4, "num_frames": -1}),
        ("vllm", {"fps": 4, "max_frames": 30}, {"fps": 4, "num_frames": 30, "max_frames": 30}),
        ("vllm", {"max_frames": 30}, {"num_frames": 30, "max_frames": 30}),
        ("rt_vlm", {"fps": 4}, {"fps": 4}),
        ("cosmos_reason_nim", {"fps": 4}, {"fps": 4}),
    ],
)
def test_fps_alone_lifts_vllms_default_frame_cap_only_on_vllm(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    sampling: dict[str, Any],
    expected: dict[str, Any],
) -> None:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment(vlm=config_mod.VlmConfig(backend=backend)))
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", **sampling), ctx)

    assert captured["json"]["media_io_kwargs"] == {"video": expected}


def test_environment_lock_rejects_a_run_flag_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(config_mod.VLM_ENV["locked"], "true")
    monkeypatch.setenv(config_mod.VLM_ENV["fps"], "2")

    from vss_cli.group import Context
    from vss_cli.group import InvalidInput
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment(vlm=config_mod.VlmConfig(fps=8)))
    ctx.extra = {"no_persist": True}
    with pytest.raises(InvalidInput, match=r"--fps is locked to 2\.0"):
        VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", fps=4), ctx)


@pytest.mark.parametrize(
    ("backend", "policy", "env_fps", "expected"),
    [
        # A fixed --max-frames (the QA benchmark) replaces an inherited rate on
        # backends that take one or the other.
        ("rt_vlm", config_mod.VlmConfig(backend="rt_vlm", fps=2), None, {"num_frames": 30}),
        ("rt_vlm", config_mod.VlmConfig(backend="rt_vlm"), "2", {"num_frames": 30}),
        ("cosmos_reason_nim", config_mod.VlmConfig(backend="cosmos_reason_nim", fps=2), None, {"num_frames": 30}),
        # A locked rate wins: the count is dropped with the existing warning.
        ("rt_vlm", config_mod.VlmConfig(backend="rt_vlm", fps=2, locked=True), None, {"fps": 2.0}),
        # vLLM takes both, so nothing is replaced.
        ("vllm", config_mod.VlmConfig(backend="vllm", fps=2), None, {"fps": 2.0, "num_frames": 30, "max_frames": 30}),
    ],
)
def test_explicit_max_frames_replaces_an_inherited_fps_where_backends_take_one(
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    policy: config_mod.VlmConfig,
    env_fps: str | None,
    expected: dict[str, Any],
) -> None:
    if env_fps is not None:
        monkeypatch.setenv(config_mod.VLM_ENV["fps"], env_fps)
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=_completion())

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment(vlm=policy))
    ctx.extra = {"no_persist": True}
    VlmGroup().run("", VlmInput(prompt="What?", media_url="http://h/clip.mp4", max_frames=30), ctx)

    assert captured["json"]["media_io_kwargs"] == {"video": expected}


# --------------------------------------------------------------------------
# --return-yes-prob (first-token yes/no probability from vLLM logprobs)
# --------------------------------------------------------------------------


def _logprob_completion(top: list[tuple[str, float]] | None) -> dict[str, Any]:
    completion = _completion("Yes")
    if top is not None:
        completion["choices"][0]["logprobs"] = {
            "content": [
                {
                    "token": top[0][0],
                    "logprob": top[0][1],
                    "top_logprobs": [{"token": t, "logprob": lp} for t, lp in top],
                }
            ]
        }
    return completion


def _run_yes_prob(
    monkeypatch: pytest.MonkeyPatch,
    completion: dict[str, Any],
    *,
    vlm: config_mod.VlmConfig | None,
    **input_kw: Any,
) -> tuple[dict[str, Any], Any]:
    captured: dict[str, Any] = {}

    def _capture(_url: str, *, json: Any, **_kw: Any) -> httpx.Response:
        captured["json"] = json
        return httpx.Response(200, json=completion)

    monkeypatch.setattr(httpx, "post", _capture)

    from vss_cli.group import Context
    from vss_cli.vlm.group import VlmGroup

    ctx = Context(deployment=_deployment(vlm=vlm))
    ctx.extra = {"no_persist": True}
    result = VlmGroup().run(
        "",
        VlmInput(prompt="Yes or No?", media_url="http://h/clip.mp4", **input_kw),
        ctx,
    )
    return captured, result


def test_return_yes_prob_requests_logprobs_and_returns_p_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    import math

    top = [("Yes", math.log(0.9)), ("No", math.log(0.05)), (" yes", math.log(0.03)), ("Answer", math.log(0.02))]
    captured, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion(top),
        vlm=config_mod.VlmConfig(backend="vllm"),
        return_yes_prob=True,
    )

    assert captured["json"]["logprobs"] is True
    assert captured["json"]["top_logprobs"] == 5
    assert result.body["answer"] == "Yes"
    assert result.body["p_yes"] == pytest.approx(0.93 / 0.98)
    assert result.body["p_no"] == pytest.approx(0.05 / 0.98)
    assert [e["token"] for e in result.body["first_token_top_logprobs"]] == ["Yes", "No", " yes", "Answer"]
    assert "yes_prob_warning" not in result.body


def test_return_yes_prob_off_leaves_request_and_body_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    captured, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion([("Yes", -0.1)]),
        vlm=config_mod.VlmConfig(backend="vllm"),
    )

    assert "logprobs" not in captured["json"]
    assert "top_logprobs" not in captured["json"]
    assert set(result.body) == {"job_id", "status", "answer", "model", "intent", "persisted"}


def test_return_yes_prob_without_logprobs_returns_null_and_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    _, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion(None),
        vlm=config_mod.VlmConfig(backend="vllm"),
        return_yes_prob=True,
    )

    assert result.exit == Exit.SUCCESS
    assert result.body["p_yes"] is None
    assert result.body["p_no"] is None
    assert result.body["first_token_top_logprobs"] is None
    assert "no choices[0].logprobs" in result.body["yes_prob_warning"]


def test_return_yes_prob_without_yes_no_token_returns_null_and_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    _, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion([("Answer", -0.1), ("The", -2.0)]),
        vlm=config_mod.VlmConfig(backend="vllm"),
        return_yes_prob=True,
    )

    assert result.body["p_yes"] is None
    assert len(result.body["first_token_top_logprobs"]) == 2
    assert "no yes/no token" in result.body["yes_prob_warning"]


@pytest.mark.parametrize("backend", ["rt_vlm", "cosmos_reason_nim"])
def test_return_yes_prob_rejected_for_other_backends(monkeypatch: pytest.MonkeyPatch, backend: str) -> None:
    captured, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion([("Yes", -0.1)]),
        vlm=config_mod.VlmConfig(backend=backend),
        return_yes_prob=True,
    )

    assert "json" not in captured
    assert result.exit == Exit.INVALID_INPUT
    assert "requires the vllm backend" in result.body["error"]


def test_return_yes_prob_rejects_positive_chunk_duration(monkeypatch: pytest.MonkeyPatch) -> None:
    captured, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion([("Yes", -0.1)]),
        vlm=config_mod.VlmConfig(backend="vllm"),
        return_yes_prob=True,
        chunk_duration=10,
    )

    assert "json" not in captured
    assert result.exit == Exit.INVALID_INPUT


def test_return_yes_prob_works_when_locked_and_keeps_locked_sampling(monkeypatch: pytest.MonkeyPatch) -> None:
    from vss_cli.group import InvalidInput
    from vss_cli.vlm.group import _apply_vlm_policy

    policy = config_mod.VlmConfig(backend="vllm", temperature=0, max_tokens=16, seed=1, locked=True)
    captured, result = _run_yes_prob(
        monkeypatch,
        _logprob_completion([("Yes", -0.1), ("No", -3.0)]),
        vlm=policy,
        return_yes_prob=True,
    )

    assert captured["json"]["logprobs"] is True
    assert captured["json"]["temperature"] == 0
    assert captured["json"]["max_tokens"] == 16
    assert captured["json"]["seed"] == 1
    assert result.body["p_yes"] is not None

    with pytest.raises(InvalidInput, match="--temperature is locked"):
        _apply_vlm_policy(
            VlmInput(prompt="p", media_url="http://h/c.mp4", return_yes_prob=True, temperature=0.5), policy
        )
