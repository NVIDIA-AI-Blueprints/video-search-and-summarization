# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""`vss configure check` reports LVS /v1/ready without treating 503 as drift.

The route is recorded on /v1/live. Readiness answers 503 both during startup
and when a required dependency (such as RTVI VLM) is unavailable, so that
answer reports `not ready` (with any surfaced reason) without failing the check.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import threading
from typing import TYPE_CHECKING
from typing import Any

from click.testing import CliRunner
import httpx
import pytest

from vss_cli import config as config_mod
from vss_cli import configure as configure_mod
from vss_cli.exits import Exit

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
    def get(url: str, **kwargs: Any) -> _Response:
        assert url == "http://example/lvs/v1/ready", url
        assert kwargs.get("follow_redirects") is False, kwargs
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


@pytest.mark.parametrize(
    ("payload", "json_fails"),
    [
        (None, True),
        (["not", "a", "dict"], False),
        ({"message": 42}, False),
    ],
)
def test_503_without_string_message_reports_not_ready_without_failing(
    tmp_path: Path, monkeypatch: Any, payload: Any, json_fails: bool
) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)
    result = _check(monkeypatch, _Response(503, payload, json_fails=json_fails))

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


def test_redirect_to_login_reports_not_ready(tmp_path: Path, monkeypatch: Any) -> None:
    requested_paths: list[str] = []

    class _RedirectHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requested_paths.append(self.path)
            if self.path == "/lvs/v1/ready":
                self.send_response(302)
                self.send_header("Location", "/login")
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif self.path == "/login":
                body = b"<html><body>login</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    try:
        monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path))
        config_mod.save(
            config_mod.Deployment(
                base_url=base_url,
                services={
                    "agent": config_mod.Service(url=f"{base_url}/api"),
                    "lvs": config_mod.Service(url=f"{base_url}/lvs"),
                },
                written_at="2026-09-18T00:00:00+00:00",
            )
        )
        monkeypatch.setattr(configure_mod, "_probe", lambda *_: (True, "HTTP 200"))
        monkeypatch.setattr(configure_mod, "_deployment_version", lambda *_: ("3.3.0", ""))

        result = CliRunner().invoke(configure_mod.configure, ["check"])
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

    assert result.exit_code == 0, result.output
    assert requested_paths == ["/lvs/v1/ready"]
    assert _lvs_ready_row(result.output) == f"  lvs ready      not ready    {base_url}/lvs/v1/ready  HTTP 302"


@pytest.mark.parametrize(
    ("raw_url", "expected_target", "expected_detail", "lvs_route_ok", "expected_exit"),
    [
        (123, "123", "invalid endpoint (expected string URL, got int)", True, 0),
        (123, "123", "invalid endpoint (expected string URL, got int)", False, int(Exit.BACKEND_UNREACHABLE)),
        ("   ", "'   '", "invalid endpoint (expected non-empty string URL)", True, 0),
    ],
)
def test_invalid_lvs_endpoint_reports_error_and_preserves_route_result(
    tmp_path: Path,
    monkeypatch: Any,
    raw_url: Any,
    expected_target: str,
    expected_detail: str,
    lvs_route_ok: bool,
    expected_exit: int,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path))
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "version": config_mod.CONFIG_VERSION,
                "base_url": "http://example",
                "written_at": "2026-09-18T00:00:00+00:00",
                "services": {
                    "agent": {"url": "http://example/api"},
                    "lvs": {"url": raw_url},
                },
            }
        ),
        encoding="utf-8",
    )

    def probe(_base_url: str, probe_path: str, _timeout: float) -> tuple[bool, str]:
        if probe_path == "/lvs/v1/live" and not lvs_route_ok:
            return False, "HTTP 404"
        return True, "HTTP 200"

    def get(*_args: Any, **_kwargs: Any) -> _Response:
        raise AssertionError("must not probe /v1/ready for an invalid endpoint")

    monkeypatch.setattr(configure_mod, "_probe", probe)
    monkeypatch.setattr(configure_mod, "_deployment_version", lambda *_: ("3.3.0", ""))
    monkeypatch.setattr("httpx.get", get)

    result = CliRunner().invoke(configure_mod.configure, ["check"])

    assert result.exit_code == expected_exit, result.output
    expected_route_status = "ok" if lvs_route_ok else "UNREACHABLE"
    expected_route_http = "HTTP 200" if lvs_route_ok else "HTTP 404"
    assert (
        f"  lvs            {expected_route_status:<12} {raw_url}  {expected_route_http}" in result.output.splitlines()
    )
    assert _lvs_ready_row(result.output) == f"  lvs ready      not ready    {expected_target}  {expected_detail}"
    assert "commands:" in result.output.splitlines()


@pytest.mark.parametrize(
    ("lvs_route_ok", "expected_exit"),
    [
        (True, 0),
        (False, int(Exit.BACKEND_UNREACHABLE)),
    ],
)
def test_malformed_lvs_url_reports_not_ready_and_preserves_route_result(
    tmp_path: Path,
    monkeypatch: Any,
    lvs_route_ok: bool,
    expected_exit: int,
) -> None:
    monkeypatch.setenv(config_mod.CONFIG_HOME_ENV, str(tmp_path))
    config_mod.save(
        config_mod.Deployment(
            base_url="http://example",
            services={
                "agent": config_mod.Service(url="http://example/api"),
                "lvs": config_mod.Service(url="http://example:bad/lvs"),
            },
            written_at="2026-09-18T00:00:00+00:00",
        )
    )

    def probe(_base_url: str, probe_path: str, _timeout: float) -> tuple[bool, str]:
        if probe_path == "/lvs/v1/live" and not lvs_route_ok:
            return False, "HTTP 404"
        return True, "HTTP 200"

    monkeypatch.setattr(configure_mod, "_probe", probe)
    monkeypatch.setattr(configure_mod, "_deployment_version", lambda *_: ("3.3.0", ""))

    result = CliRunner().invoke(configure_mod.configure, ["check"])

    assert result.exit_code == expected_exit, result.output
    expected_route_status = "ok" if lvs_route_ok else "UNREACHABLE"
    expected_route_http = "HTTP 200" if lvs_route_ok else "HTTP 404"
    assert (
        f"  lvs            {expected_route_status:<12} http://example:bad/lvs  {expected_route_http}"
        in result.output.splitlines()
    )
    assert (
        _lvs_ready_row(result.output)
        == "  lvs ready      not ready    http://example:bad/lvs/v1/ready  InvalidURL: Invalid port: 'bad'"
    )
    assert "commands:" in result.output.splitlines()


def test_unreachable_lvs_live_route_still_reports_ready_and_exits_3(tmp_path: Path, monkeypatch: Any) -> None:
    _configured(tmp_path, monkeypatch, lvs=True)

    def probe(_base_url: str, probe_path: str, _timeout: float) -> tuple[bool, str]:
        if probe_path == "/lvs/v1/live":
            return False, "HTTP 404"
        return True, "HTTP 200"

    monkeypatch.setattr(configure_mod, "_probe", probe)
    result = _check(monkeypatch, _Response(200))

    assert result.exit_code == 3, result.output
    assert "  lvs            UNREACHABLE  http://example/lvs  HTTP 404" in result.output.splitlines()
    assert _lvs_ready_row(result.output) == "  lvs ready      ready        http://example/lvs/v1/ready  HTTP 200"
