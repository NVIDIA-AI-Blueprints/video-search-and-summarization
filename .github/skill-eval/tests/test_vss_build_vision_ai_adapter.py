# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Contract tests for the vss-build-vision-ai Harbor adapter."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
ADAPTER_PATH = REPO_ROOT / ".github/skill-eval/adapters/vss-build-vision-ai/generate.py"
SKILL_DIR = REPO_ROOT / "skills/vss-build-vision-ai"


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
    result = subprocess.run(
        [
            sys.executable,
            str(ADAPTER_PATH),
            "--output-dir",
            str(tmp_path),
            "--skill-dir",
            str(SKILL_DIR),
            "--spec",
            str(spec_path),
            *extra_args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )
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
    result = subprocess.run(
        [
            sys.executable,
            str(ADAPTER_PATH),
            "--output-dir",
            str(tmp_path),
            "--skill-dir",
            str(SKILL_DIR),
            "--spec",
            str(spec_path),
            "--all-platforms",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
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
    result = subprocess.run(
        [
            sys.executable,
            str(ADAPTER_PATH),
            "--output-dir",
            str(tmp_path),
            "--skill-dir",
            str(SKILL_DIR),
            "--spec",
            str(spec_path),
            "--platform",
            "ANY",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "ANY" in result.stderr
    assert not (tmp_path / spec_path.stem / "any").exists()
