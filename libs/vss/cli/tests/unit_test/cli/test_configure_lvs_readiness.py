# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""`vss configure check` reports LVS /v1/ready without treating 503 as drift.

The route is recorded on /v1/live. Readiness answers 503 both during startup
and when a required dependency (such as RTVI VLM) is unavailable, so that
answer reports `not ready` (with any surfaced reason) without failing the check.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from click.testing import CliRunner
import httpx
import pytest

from vss_cli import config as config_mod
from vss_cli import configure as configure_mod

if TYPE_CHECKING:
    from pathlib import Path


class _Response:
    def __init__(self, status_code: int, payload: Any = None, *, json_fails: bool = False) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_fails = json_fails

    def json(self) -> Any:
        if self._json_fails:
            raise ValueError("not JSON")
        return self._payload


def _configured(tmp_path: Path, monkeypatch: Any, *, lvs: bool) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path))
    services = {"agent": config_mod.Service(url="http://example/api")}
    if lvs:
        services["lvs"] = config_mod.Service(url="http://example/lvs")
    config_mod.save(
        config_mod.Deployment(
            base_url="http://example",
            services=services,
            written_at="2026-09-18T00:00:00+00:00",
        )
    )
    monkeypatch.setattr(configure_mod, "_probe", lambda *_: (True, "HTTP 200"))
    monkeypatch.setattr(configure_mod, "_deployment_version", lambda *_: ("3.3.0", ""))


def _check(monkeypatch: Any, response: _Response | Exception) -> Any:
    def get(url: str, **_kwargs: Any) -> _Response:
        assert url == "http://example/lvs/v1/ready", url
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr("httpx.get", get)
    return CliRunner().invoke(configure_mod.configure, ["check"])


def _lvs_ready_row(output: str) -> str:
    rows = [line for line in output.splitlines() if line.startswith("  lvs ready")]
    assert len(rows) == 1, f"expected one lvs ready row, got {rows!r} in:\n{output}"
    return rows[0]


def test_ready_is_reported(tmp_path: Path, monkeypatch: Any) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(monkeypatch, _Response(200))

    assert result.exit_code == 0, result.output
    assert _lvs_ready_row(result.output) == "  lvs ready      ready        http://example/lvs/v1/ready  HTTP 200"


@pytest.mark.parametrize(
    ("message", "expected_detail"),
    [
        ("RTVI VLM service is not ready", "HTTP 503 (RTVI VLM service is not ready)"),
        ("VIA stream handler not initialized", "HTTP 503 (VIA stream handler not initialized)"),
    ],
)
def test_503_json_reports_not_ready_with_reason_without_failing(
    tmp_path: Path, monkeypatch: Any, message: str, expected_detail: str
) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(
        monkeypatch,
        _Response(503, {"code": "DependencyUnavailable", "message": message}),
    )

    assert result.exit_code == 0, result.output
    assert (
        _lvs_ready_row(result.output) == f"  lvs ready      not ready    http://example/lvs/v1/ready  {expected_detail}"
    )


def test_503_non_json_reports_not_ready_without_failing(tmp_path: Path, monkeypatch: Any) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(monkeypatch, _Response(503, json_fails=True))

    assert result.exit_code == 0, result.output
    assert _lvs_ready_row(result.output) == "  lvs ready      not ready    http://example/lvs/v1/ready  HTTP 503"


@pytest.mark.parametrize("status_code", [404, 500])
def test_other_http_statuses_report_not_ready(tmp_path: Path, monkeypatch: Any, status_code: int) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(monkeypatch, _Response(status_code))

    assert result.exit_code == 0, result.output
    assert (
        _lvs_ready_row(result.output)
        == f"  lvs ready      not ready    http://example/lvs/v1/ready  HTTP {status_code}"
    )


def test_request_error_reports_not_ready(tmp_path: Path, monkeypatch: Any) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(monkeypatch, httpx.ConnectError("connection refused"))

    assert result.exit_code == 0, result.output
    assert (
        _lvs_ready_row(result.output)
        == "  lvs ready      not ready    http://example/lvs/v1/ready  ConnectError: connection refused"
    )


def test_a_deployment_without_lvs_skips_the_probe(tmp_path: Path, monkeypatch: Any) -> None:
    _configured(tmp_path, monkeypatch, lvs=False)

    def get(*_args: Any, **_kwargs: Any) -> _Response:
        raise AssertionError("no readiness probe without a recorded lvs service")

    monkeypatch.setattr("httpx.get", get)
    result = CliRunner().invoke(configure_mod.configure, ["check"])

    assert result.exit_code == 0, result.output
    assert "lvs ready" not in result.output
