# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
import sys
from pathlib import Path

PERF_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PERF_ROOT.parents[3]
sys.path.insert(0, str(REPO_ROOT / "libs" / "vss-perf-reporting" / "src"))
sys.path.insert(0, str(PERF_ROOT / "benchmark"))

from vss_perf_ba_adapter import failure_payload, to_test_cases  # noqa: E402
from vss_perf_reporting import VSSBenchmarkResult, build_and_save  # noqa: E402


def test_ba_adapter_preserves_native_metrics(tmp_path) -> None:
    native = {
        "success": True,
        "setup": "warehouse_2d_kafka_playback",
        "correction": "topic_summary_minus_raw",
        "duration_seconds": 60,
        "warmup_seconds": 10,
        "raw": {"count": 100},
        "topics": {"behavior": {"corrected": {"p99_s": 0.12}}},
        "kpis": {"passed": True, "violations": []},
    }
    test_cases = to_test_cases(native)
    path = build_and_save(
        tmp_path,
        "Behavior-Analytics",
        test_cases,
        config_id="warehouse-2d",
        run_id="behavior-analytics_warehouse-2d_20261023_121500",
        benchmark_name="quick_test",
        benchmark_mode="kafka_playback",
        passed=1,
        failed=0,
    )
    result = json.loads(path.read_text())
    VSSBenchmarkResult.model_validate(result)
    assert path.name == "behavior-analytics_warehouse-2d_20261023_121500.json"
    assert result["metadata"]["service"] == "Behavior-Analytics"
    assert result["test_cases"][0]["metrics"]["topics"] == native["topics"]


def test_ba_failure_is_a_canonical_failed_test_case() -> None:
    native = failure_payload(
        scenario="quick_test",
        config_id="warehouse-2d",
        stage="deploy",
        message="boom",
    )
    test_case = to_test_cases(native)[0]
    assert test_case["status"] == "FAIL"
    assert test_case["error"] == {"stage": "deploy", "message": "boom"}


def test_execution_outcome_preserves_kpis_and_rejects_missing_measurements(tmp_path, monkeypatch):
    import copy
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "execution_outcome_entrypoint", PERF_ROOT / "benchmark/core/vss_perf_benchmark.py"
    )
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    monkeypatch.setattr(runner, "discover_platform", lambda **_: {"gpu": {"model": "fixture", "count": 1}})
    args = runner.parse_args(["--output-json", str(tmp_path / "result.json")])
    violations = ["fixture.p99_s 2 > 1"]
    payload = {
        "success": False, "kpis": {"passed": False, "violations": violations},
        "error": "KPI violations: " + "; ".join(violations), "raw": {"count": 10},
        "topics": {"fixture": {"present": True, "count": 10, "corrected": {"count": 10, "p99_s": 2}}},
    }
    for missing, native_error in [(False, False), (True, False), (False, True)]:
        native = copy.deepcopy(payload)
        if missing:
            native["topics"]["fixture"]["present"] = False
        if native_error:
            native["failure_stage"] = "benchmark"
        path = runner._write_canonical_result(native, args)
        report = json.loads(path.read_text())
        assert report["metadata"]["execution_outcome"] == (
            "error" if missing or native_error else "completed"
        )
        assert report["summary"]["failed"] > 0
