# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""LVS execution failures retain their measurements and explicit operational status."""
import importlib.util
import json
from pathlib import Path
import sys
import warnings
from types import SimpleNamespace

import pytest

CORE = Path(__file__).resolve().parents[1] / "benchmark/core"
sys.path.insert(0, str(CORE))
spec = importlib.util.spec_from_file_location("lvs_execution_reporting", CORE / "vss_perf_benchmark.py")
runner = importlib.util.module_from_spec(spec)
with warnings.catch_warnings():
    warnings.filterwarnings("ignore", message="The pynvml package is deprecated", category=FutureWarning)
    spec.loader.exec_module(runner)


@pytest.mark.parametrize("failed", [0, 1])
def test_lvs_failed_scenario_marks_execution_error_without_changing_metrics(tmp_path, monkeypatch, failed):
    monkeypatch.setattr(runner, "discover_platform", lambda **_: {"gpu": {"model": "fixture", "count": 1}})
    target = tmp_path / "result.json"
    cases = [{"test_case_id": "burst", "status": "FAIL" if failed else "PASS",
              "metrics": {"throughput": 1.5}}]
    path = runner.write_vss_result_json(
        SimpleNamespace(output_json=str(target)), {"gpu_count": 1}, {}, "fixture", cases,
        benchmark_names=["file_burst_test"], benchmark_modes=["file_burst"],
        output_base_dir=str(tmp_path), duration_seconds=10, passed=1-failed, failed=failed,
    )
    assert path is not None
    report = json.loads(Path(path).read_text())
    assert report["metadata"]["execution_outcome"] == ("error" if failed else "completed")
    assert report["summary"]["failed"] == failed
    assert report["test_cases"] == cases


def test_cleanup_failure_marks_execution_error_without_changing_passed_measurements(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'discover_platform', lambda **_: {'gpu': {'model': 'fixture', 'count': 1}})
    cases = [{'test_case_id': 'file', 'status': 'PASS', 'metrics': {'throughput': 1.5}}]
    path = runner.write_vss_result_json(
        SimpleNamespace(output_json=str(tmp_path / 'report.json')), {'gpu_count': 1}, {}, 'fixture', cases,
        benchmark_names=['single_file_test'], benchmark_modes=['single_file'],
        output_base_dir=str(tmp_path), duration_seconds=10, passed=1, failed=0,
        operational_failure=True,
    )
    report = json.loads(Path(path).read_text())
    assert report['metadata']['execution_outcome'] == 'error'
    assert report['test_cases'] == cases
    assert report['summary']['passed'] == 1


def test_cleanup_error_cannot_leave_a_scenario_successful(tmp_path, monkeypatch):
    from unittest.mock import Mock
    benchmark = Mock()
    benchmark.execute.return_value = {
        'scenario_dir': str(tmp_path), 'total_test_cases': 1, 'successful_test_cases': 1,
        'failed_test_cases': 0, 'test_cases': [{'success': True}],
    }
    benchmark.cleanup_resources.side_effect = RuntimeError('fixture teardown failed')
    monkeypatch.setattr(runner, 'create_benchmark_instance', lambda *args: benchmark)
    monkeypatch.setattr(runner, 'setup_signal_handlers', lambda: lambda _: None)
    result = runner.run_single_scenario(
        'single_file_test', {'benchmark_mode': 'single_file'}, {}, {}, 'http://fixture.invalid',
        str(tmp_path), SimpleNamespace(config_id='fixture', output_json=None),
    )
    assert not result['success']
    assert result['cleanup_failed']
    assert 'fixture teardown failed' in result['error']
    assert result['successful_test_cases'] == 1
