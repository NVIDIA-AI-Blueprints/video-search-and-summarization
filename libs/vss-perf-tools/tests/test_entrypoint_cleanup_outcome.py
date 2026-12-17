# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Late teardown errors must reach Jenkins without masking the workload exit."""
import os
from pathlib import Path
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("service", ["rt-vlm", "rt-embed"])
@pytest.mark.parametrize("workload,teardown,expected", [(0, 0, 0), (0, 9, 9), (7, 9, 7)])
def test_rtvi_teardown_status_preserves_original_failure(tmp_path, service, workload, teardown, expected):
    source = (REPO / f"services/rtvi/{service}/perf/scripts/run_benchmark.sh").read_text()
    # Execute the actual trap body with fixture commands; no deployments or GPUs.
    cleanup = source[source.index("cleanup() {"):source.index("trap cleanup EXIT")]
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    command = scripts / "native_teardown_perf_env.sh"
    command.write_text(f"#!/bin/sh\nexit {teardown}\n")
    command.chmod(0o700)
    result = subprocess.run(
        ["bash", "-c", 'collect_diagnostics() { echo diagnostics; }\n' + cleanup +
         f"\ntrap cleanup EXIT\nexit {workload}\n"],
        env={**os.environ, "PERF_ROOT": str(tmp_path)}, capture_output=True, text=True,
    )
    assert result.returncode == expected, result.stderr
    assert "diagnostics" in result.stdout
