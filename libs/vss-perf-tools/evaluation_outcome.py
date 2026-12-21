# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Recognize completed latency evaluations without weakening native KPI checks."""
from collections.abc import Mapping
import math
import re

_NUMBER = r'[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?'
_LATENCY_LIMIT = re.compile(r'[\w.-]+\.(?:avg_s|p50_s|p95_s|p99_s|max_s) ' + _NUMBER + r' > ' + _NUMBER)


def latency_kpi_failure(payload, measurement_key, return_code=1):
    """Only measured latency-limit breaches are nonfatal; missing/error data is fatal.

    The native runner still decides thresholds and test results. This function
    changes only the canonical entrypoint's process exit status after publication.
    """
    if not isinstance(payload, Mapping) or measurement_key not in ('topics', 'endpoints'):
        return False
    if return_code not in (0, 1) or payload.get('success') is not False or payload.get('failure_stage'):
        return False
    measurements = payload.get(measurement_key)
    kpis = payload.get('kpis')
    if not isinstance(measurements, Mapping) or not measurements or not isinstance(kpis, Mapping):
        return False
    violations = kpis.get('violations')
    if kpis.get('passed') is not False or not isinstance(violations, list) or not violations:
        return False
    if not all(isinstance(item, str) and _LATENCY_LIMIT.fullmatch(item) for item in violations):
        return False
    if payload.get('error') != 'KPI violations: ' + '; '.join(violations):
        return False
    for measured in measurements.values():
        if not isinstance(measured, Mapping) or measured.get('present') is not True:
            return False
        values = measured.get('corrected', measured)
        # BA's native correction retains counts in total, not corrected. VAA
        # keeps endpoint counts beside its latency values. Do not modify either
        # native payload or its KPI decisions to normalize these layouts.
        samples = measured.get('total', values) if measurement_key == 'topics' else measured
        if not isinstance(values, Mapping) or not values or not isinstance(samples, Mapping):
            return False
        if not _positive_count(samples.get('count')):
            return False
    raw = payload.get('raw')
    if measurement_key == 'topics' and (not isinstance(raw, Mapping) or not _positive_count(raw.get('count'))):
        return False
    return True


def _positive_count(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value > 0)
