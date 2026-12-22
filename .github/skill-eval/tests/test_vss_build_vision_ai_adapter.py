# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for the vss-build-vision-ai Harbor adapter."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_PATH = REPO_ROOT / ".github/skill-eval/adapters/vss-build-vision-ai/generate.py"
SKILL_DIR = REPO_ROOT / "skills/vss-build-vision-ai"


def _load_adapter():
    spec = importlib.util.spec_from_file_location(
        "vss_build_vision_ai_adapter", ADAPTER_PATH
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_adapter(
    output_dir: Path, spec_path: Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(ADAPTER_PATH),
            "--output-dir",
            str(output_dir),
            "--skill-dir",
            str(SKILL_DIR),
            "--spec",
            str(spec_path),
            *extra_args,
        ],
        check=False,
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("spec_name", "extra_args"),
    [
        ("alerts_realtime_inference_intake.json", []),
        ("alerts_realtime_inference_plans.json", ["--platform", "ANY"]),
    ],
)
def test_any_platform_generates_zero_gpu_tasks(
    tmp_path: Path, spec_name: str, extra_args: list[str]
) -> None:
    spec_path = SKILL_DIR / "evals" / spec_name
    result = _run_adapter(tmp_path, spec_path, *extra_args)
    assert result.returncode == 0, result.stderr
    assert "not in PLATFORMS table" not in result.stderr

    stem = spec_path.stem
    any_dir = tmp_path / stem / "any"
    assert any_dir.is_dir()
    step_toml = any_dir / "step-1" / "task.toml"
    meta = tomllib.loads(step_toml.read_text(encoding="utf-8"))["metadata"]
    assert meta["platform"] == "ANY"
    assert meta["gpu_count"] == 0
    assert "gpu_type" not in meta
    assert "brev_search" not in meta
    assert "min_vram_gb_per_gpu" not in meta
    assert meta["runtime_deploy"] is False


def test_all_platforms_excludes_any_for_deployment_specs(tmp_path: Path) -> None:
    spec_path = SKILL_DIR / "evals/alerts_cv_response_parser.json"
    result = _run_adapter(tmp_path, spec_path, "--all-platforms")
    assert result.returncode == 0, result.stderr
    assert "not in PLATFORMS table" not in result.stderr

    stem_dir = tmp_path / spec_path.stem
    assert not (stem_dir / "any").exists()

    platform_dirs = sorted(p.name for p in stem_dir.iterdir() if p.is_dir())
    assert platform_dirs == ["h100", "l40s", "rtxpro6000bw"]

    task_tomls = sorted(stem_dir.glob("*/*/task.toml"))
    assert task_tomls
    for task_toml in task_tomls:
        meta = tomllib.loads(task_toml.read_text(encoding="utf-8"))["metadata"]
        assert meta["platform"] != "ANY"
        assert meta["runtime_deploy"] is True
        assert meta["gpu_count"] == 2
        assert meta["gpu_type"]
        assert meta["brev_search"]
        assert meta["min_vram_gb_per_gpu"] > 0


def test_explicit_any_rejected_for_deployment_specs(tmp_path: Path) -> None:
    spec_path = SKILL_DIR / "evals/alerts_cv_response_parser.json"
    result = _run_adapter(tmp_path, spec_path, "--platform", "ANY")
    assert result.returncode != 0
    assert "ANY" in result.stderr
    assert not (tmp_path / spec_path.stem / "any").exists()


def test_non_deploying_spec_without_any_declaration_rejects_any(
    tmp_path: Path,
) -> None:
    """Isolate the `"ANY" in spec_platforms` restriction (runtime_deploy is false)."""
    spec_path = SKILL_DIR / "evals/alerts_vlm_lvs_subtitle.json"
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec["runtime_deploy"] is False
    assert "ANY" not in spec["resources"]["platforms"]

    # --all-platforms must exclude ANY when the spec does not declare it.
    all_out = tmp_path / "all"
    all_res = _run_adapter(all_out, spec_path, "--all-platforms")
    assert all_res.returncode == 0, all_res.stderr
    stem_dir = all_out / spec_path.stem
    assert not (stem_dir / "any").exists()
    platform_dirs = sorted(p.name for p in stem_dir.iterdir() if p.is_dir())
    assert platform_dirs == ["h100", "l40s", "rtxpro6000bw"]
    for platform_name in platform_dirs:
        meta = tomllib.loads(
            (stem_dir / platform_name / "task.toml").read_text(encoding="utf-8")
        )["metadata"]
        assert meta["platform"] != "ANY"
        assert meta["runtime_deploy"] is False
        assert meta["gpu_count"] == 2
        assert meta["gpu_type"]
        assert meta["brev_search"]
        assert meta["min_vram_gb_per_gpu"] > 0

    # Explicit --platform ANY must be rejected.
    explicit_out = tmp_path / "explicit"
    explicit_res = _run_adapter(explicit_out, spec_path, "--platform", "ANY")
    assert explicit_res.returncode != 0
    assert "ANY" in explicit_res.stderr
    assert not (explicit_out / spec_path.stem / "any").exists()

    # Direct generate_task("ANY", ...) must also reject the spec.
    adapter = _load_adapter()
    direct_spec = dict(spec)
    direct_spec["_source_path"] = str(spec_path)
    direct_out = tmp_path / "direct"
    with pytest.raises(ValueError, match="ANY"):
        adapter.generate_task(
            "ANY",
            direct_spec,
            direct_out,
            SKILL_DIR,
            None,
            None,
            None,
            None,
            None,
        )
    assert not (direct_out / spec_path.stem / "any").exists()


def test_deploying_spec_declaring_any_rejected_in_discovery_and_generate_task(
    tmp_path: Path,
) -> None:
    """Isolate the `not runtime_deploy` restriction (spec declares resources.platforms.ANY)."""
    source_path = SKILL_DIR / "evals/alerts_realtime_inference_intake.json"
    spec = json.loads(source_path.read_text(encoding="utf-8"))
    assert "ANY" in spec["resources"]["platforms"]
    spec["runtime_deploy"] = True

    copied_spec_path = tmp_path / "alerts_realtime_inference_intake_deploy.json"
    copied_spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    # Automatic platform discovery (no --platform / --all-platforms) must reject ANY.
    auto_out = tmp_path / "auto"
    auto_res = _run_adapter(auto_out, copied_spec_path)
    assert auto_res.returncode != 0
    assert "ANY" in auto_res.stderr
    assert "runtime_deploy=false" in auto_res.stderr
    assert not (auto_out / copied_spec_path.stem / "any").exists()

    # Explicit --platform ANY must also be rejected.
    explicit_out = tmp_path / "explicit"
    explicit_res = _run_adapter(explicit_out, copied_spec_path, "--platform", "ANY")
    assert explicit_res.returncode != 0
    assert "ANY" in explicit_res.stderr
    assert not (explicit_out / copied_spec_path.stem / "any").exists()

    # --all-platforms must exclude ANY when runtime_deploy is true.
    all_out = tmp_path / "all"
    all_res = _run_adapter(all_out, copied_spec_path, "--all-platforms")
    assert all_res.returncode == 0, all_res.stderr
    stem_dir = all_out / copied_spec_path.stem
    assert not (stem_dir / "any").exists()
    assert sorted(p.name for p in stem_dir.iterdir() if p.is_dir()) == [
        "h100",
        "l40s",
        "rtxpro6000bw",
    ]

    # Direct generate_task("ANY", ...) must reject the spec.
    adapter = _load_adapter()
    direct_spec = dict(spec)
    direct_spec["_source_path"] = str(copied_spec_path)
    direct_out = tmp_path / "direct"
    with pytest.raises(ValueError, match="ANY"):
        adapter.generate_task(
            "ANY",
            direct_spec,
            direct_out,
            SKILL_DIR,
            None,
            None,
            None,
            None,
            None,
        )
    assert not (direct_out / copied_spec_path.stem / "any").exists()
