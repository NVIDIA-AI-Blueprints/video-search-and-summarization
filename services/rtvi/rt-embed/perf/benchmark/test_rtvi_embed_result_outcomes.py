# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

import copy
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rtvi_perf_benchmark import (
    BENCHMARK_TEST_FAILURE_EXIT_CODE,
    _execution_outcome,
    _canonical_test_cases_with_outcomes,
    benchmark_suite_exit_code,
    run_single_scenario,
)
from vss_perf_common import build_result


class RTVIEmbedBenchmarkResultOutcomeTest(unittest.TestCase):
    def test_execution_errors_are_distinct_from_completed_kpi_failures(self):
        for case, expected in (
            ({"success": True}, "completed"),
            ({"success": False}, "completed"),
            ({"success": False, "error": {"stage": "kpi_validation"}}, "completed"),
            ({"success": False, "error": "request timed out"}, "error"),
            ({"success": False, "resource_bound": True}, "error"),
            ({"success": True, "fixed_load_latency_complete": False}, "error"),
        ):
            with self.subTest(case=case):
                outcome = _execution_outcome({"test_cases": [case]})
                self.assertEqual(outcome, expected)
                report = build_result("RTVI", "execution-fixture", [], passed=0, failed=0,
                                      execution_outcome=outcome)
                self.assertEqual(report["metadata"]["execution_outcome"], expected)
        self.assertEqual(_execution_outcome({"test_cases": []}), "error")
        self.assertEqual(_execution_outcome({"error": "connection lost", "test_cases": [{"success": True}]}), "error")

    def test_summary_counts_expanded_cases_without_changing_native_outcomes(self):
        for mode in ("concurrency", "text_embedding_concurrency"):
            for count, failed in ((3, 0), (6, 0), (6, 1)):
                with (
                    self.subTest(mode=mode, count=count, failed=failed),
                    TemporaryDirectory() as root,
                ):
                    native = {
                        "scenario_dir": root,
                        "total_test_cases": 1,
                        "successful_test_cases": 1,
                        "failed_test_cases": 0,
                        "test_cases": [{"test_case_id": "workload", "success": True}],
                    }
                    original = copy.deepcopy(native)
                    cases = [
                        {
                            "test_case_id": f"workload_concurrency_{index + 1}",
                            "status": "FAIL" if index < failed else "PASS",
                            "config": {"concurrency_level": index + 1},
                            "metrics": {"throughput": {"requests_per_second": index + 0.5}},
                        }
                        for index in range(count)
                    ]
                    benchmark = Mock(backend_type="rtvi_embed")
                    benchmark.execute.return_value = native
                    output = Path(root) / "report.json"
                    with (
                        patch(
                            "rtvi_perf_benchmark.create_benchmark_instance",
                            return_value=benchmark,
                        ),
                        patch(
                            "rtvi_perf_benchmark.setup_signal_handlers",
                            return_value=lambda _: None,
                        ),
                        patch(
                            "rtvi_perf_benchmark.rtvi_embed_execution_results_to_test_cases",
                            return_value=cases,
                        ),
                        patch(
                            "rtvi_perf_benchmark.discover_platform",
                            return_value={"gpu": {"model": "fixture", "count": 1}},
                        ),
                    ):
                        result = run_single_scenario(
                            SimpleNamespace(config_id="fixture", output_json=str(output)),
                            "expanded_case_test",
                            {"benchmark_mode": mode},
                            {"backend_type": "rtvi_embed"},
                            "http://fixture.invalid",
                            root,
                        )
                    report = json.loads(output.read_text())
                    self.assertEqual(report["metadata"]["execution_outcome"], "completed")
                    self.assertEqual(report["summary"]["total_tests"], count)
                    self.assertEqual(report["summary"]["passed"], count - failed)
                    self.assertEqual(report["summary"]["failed"], failed)
                    self.assertEqual(
                        report["summary"]["overall_status"],
                        "PARTIAL" if failed else "PASS",
                    )
                    self.assertEqual(report["test_cases"], cases)
                    self.assertEqual(native, original)
                    self.assertEqual(result["total_test_cases"], 1)
                    self.assertEqual(result["successful_test_cases"], 1)
                    self.assertTrue(result["success"])
                    benchmark.cleanup_resources.assert_called_once_with()

    def test_completed_test_failure_has_dedicated_exit_code_and_details(self):
        native = {
            "benchmark_mode": "max_live_streams",
            "test_cases": [
                {
                    "test_case_id": "max_live_streams_case_10sec",
                    "success": True,
                    "capacity_success": True,
                    "max_sustainable_streams": 102,
                    "fixed_load_latency_complete": False,
                    "unreached_latency_plateau_counts": [128],
                }
            ],
        }
        adapted = [
            {
                "test_case_id": "max_live_streams_case_10sec",
                "metrics": {"throughput": {"max_sustainable_streams": 102}},
            }
        ]

        cases = _canonical_test_cases_with_outcomes(adapted, native, "max_live_streams")

        self.assertEqual(cases[0]["status"], "FAIL")
        self.assertEqual(cases[0]["error"]["stage"], "kpi_validation")
        self.assertEqual(
            cases[0]["error"]["details"]["unreached_latency_plateau_counts"], [128]
        )
        report = build_result(
            "RTVI-Embed",
            "test-run",
            cases,
            passed=0,
            failed=1,
        )
        self.assertEqual(report["summary"]["overall_status"], "FAIL")
        self.assertEqual(report["test_cases"][0]["status"], "FAIL")
        self.assertEqual(
            benchmark_suite_exit_code(
                [{"total_test_cases": 1, "successful_test_cases": 0, "failed_test_cases": 1}]
            ),
            BENCHMARK_TEST_FAILURE_EXIT_CODE,
        )

    def test_adapter_omitted_failure_is_retained_in_report(self):
        cases = _canonical_test_cases_with_outcomes(
            [],
            {
                "test_cases": [
                    {"test_case_id": "case", "success": False, "error": "request timed out"}
                ]
            },
            "file_burst",
        )

        self.assertEqual(cases[0]["test_case_id"], "case")
        self.assertEqual(cases[0]["status"], "FAIL")
        self.assertEqual(cases[0]["error"]["message"], "request timed out")

    def test_operational_failures_remain_fatal(self):
        for result in (
            {"total_test_cases": 0, "failed_test_cases": 0},
            {"total_test_cases": 1, "failed_test_cases": 1, "cleanup_failed": True},
            {"total_test_cases": 1, "failed_test_cases": 1, "report_generation_failed": True},
        ):
            with self.subTest(result=result):
                self.assertEqual(benchmark_suite_exit_code([result]), 1)

    def test_scenario_execution_outcome_controls_process_status(self):
        for outcome, expected in (("completed", 3), ("error", 1), ("timeout", 1), ("aborted", 1)):
            with self.subTest(outcome=outcome):
                self.assertEqual(benchmark_suite_exit_code([
                    {"total_test_cases": 1, "failed_test_cases": 1, "execution_outcome": outcome}
                ]), expected)
        self.assertEqual(benchmark_suite_exit_code([]), 1)

    def test_native_outcome_reaches_suite_and_report_without_changing_measurements(self):
        import copy
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace
        from unittest.mock import Mock, patch
        from rtvi_perf_benchmark import run_single_scenario

        for error, expected, exit_code, upload in (
                (None, "completed", 3, False), ("request timed out", "error", 1, False),
                (None, "completed", 1, True)):
            with self.subTest(error=error), TemporaryDirectory() as root:
                native_case = {"test_case_id": "latency", "success": False}
                if error:
                    native_case["error"] = error
                native = {"scenario_dir": root, "total_test_cases": 1,
                          "successful_test_cases": 0, "failed_test_cases": 1,
                          "test_cases": [native_case]}
                original = copy.deepcopy(native)
                benchmark = Mock(backend_type="rtvi_vlm")
                benchmark.execute.return_value = native
                output = Path(root) / "report.json"
                with patch("rtvi_perf_benchmark.create_benchmark_instance", return_value=benchmark), \
                        patch("rtvi_perf_benchmark.setup_signal_handlers", return_value=lambda _: None), \
                        patch("rtvi_perf_benchmark.rtvi_vlm_execution_results_to_test_cases", return_value=[{
                            "test_case_id": "latency", "metrics": {"latency": {"p95_s": .2}}
                        }]), patch("rtvi_perf_benchmark.discover_platform", return_value={"gpu": {"model": "fixture", "count": 1}}), \
                        patch("rtvi_perf_benchmark.upload_result_file", return_value=False):
                    result = run_single_scenario(
                        SimpleNamespace(config_id="fixture", output_json=str(output), upload=upload),
                        "latency", {"benchmark_mode": "single_file"}, {"backend_type": "rtvi_vlm"},
                        "http://fixture.invalid", root,
                    )
                report = json.loads(output.read_text())
                self.assertEqual(result["execution_outcome"], expected)
                self.assertEqual(benchmark_suite_exit_code([result]), exit_code)
                self.assertEqual(report["metadata"]["execution_outcome"], expected)
                self.assertEqual(report["summary"]["overall_status"], "FAIL")
                self.assertEqual(report["test_cases"][0]["metrics"]["latency"]["p95_s"], .2)
                self.assertEqual(native, original)

    def test_all_passing_cases_return_success(self):
        self.assertEqual(
            benchmark_suite_exit_code(
                [{"total_test_cases": 1, "successful_test_cases": 1, "failed_test_cases": 0}]
            ),
            0,
        )


if __name__ == "__main__":
    unittest.main()
