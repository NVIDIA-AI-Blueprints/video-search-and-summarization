#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Execute the checked-in model-routing notebook from beginning to end.

CI inputs are injected in memory just before the notebook's "Derived"
settings; the checked-in source is never modified and the executed copy is
never persisted. The run is real: the router is built from the pinned
Switchyard ref, serves live requests to the upstream, and the VSS repoint
is composed and validated offline. Routing stays disabled by default.

The notebook's code cells are plain Python, so they execute directly in one
shared namespace using only the standard library.

ROUTE_VLM=true adds the VLM route to the run: the stub judge alternates its
verdict between the two tiers so both answer targets serve, and the router
starts without a GPU, so the native-video probe reports itself skipped.
"""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
import os
import sys
import threading
import traceback
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NOTEBOOK_RELATIVE_PATH = Path("deploy/docker/scripts/deploy_vss_switchyard.ipynb")

_DEFAULT_UPSTREAM = "https://inference-api.nvidia.com/v1"

# Tried in order until two distinct ids authorize with the run's credential.
# Different keys are scoped to different routes, so the targets are selected
# per run instead of hardcoded.
_CANDIDATE_TARGETS = (
    "azure/anthropic/claude-opus-5",
    "aws/anthropic/bedrock-claude-opus-5",
    "openai/openai/gpt-5.6-sol",
    "openai/openai/gpt-5.6-luna",
)

_DERIVED_SETTINGS_MARKER = (
    "# ================== Derived (no need to touch) =================="
)

# Output lines the executed notebook must have printed for the run to count.
_READINESS_MARKERS = (
    "ROUTER_VERIFIED:",
    "VSS_ROUTING_COMPOSE: valid",
    "NEMOCLAW_ROUTING: True; bind=0.0.0.0",
    "NEMOCLAW_ROUTING_READY:",
    "ROUTER_POLICY_LIFECYCLE:",
)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def _vlm_markers() -> tuple[str, ...]:
    """The VLM lines the run must print when ROUTE_VLM is on."""
    return ("VLM_ROUTER_VERIFIED:", "VLM_VIDEO_PROBE:", "VSS_VLM_REPOINT_VERIFIED:") if _truthy(os.environ.get("ROUTE_VLM")) else ()


def _teardown_marker() -> str:
    """The teardown line the run must print for the ROUTER_TEARDOWN it was given."""
    torn = _truthy(os.environ.get("ROUTER_TEARDOWN", "true"))
    return "ROUTER_TEARDOWN: done" if torn else "ROUTER_TEARDOWN: skipped"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _notebook_parameters() -> tuple[str, ...]:
    """The setup runner's parameter contract for this notebook.

    Loaded by file path because `.github` is not an importable package. One
    table means CI cannot inject a name the notebook no longer binds. Every
    value is a string; the notebook parses booleans and integers itself.
    """
    path = _repo_root() / "deploy" / "docker" / "scripts" / "run_setup_notebook.py"
    spec = importlib.util.spec_from_file_location("run_setup_notebook", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load {path}")
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    return runner.parameters_for(_repo_root() / NOTEBOOK_RELATIVE_PATH)


class _MockUpstreamHandler(BaseHTTPRequestHandler):
    """Minimal OpenAI-compatible completion endpoint. Echoes the requested
    model id so the router's decision log attributes each request to the
    target that was actually routed. A judge call carries a response_format;
    it gets a packaged capability verdict that alternates between the tiers.
    A call to a VLM id without an image or video part is refused, so a route
    that drops the media on the way to the judge or to a target fails the run."""

    verdicts = 0

    def do_POST(self):  # noqa: N802 - http.server contract
        length = int(self.headers.get("Content-Length", 0))
        request = json.loads(self.rfile.read(length) or b"{}")
        if str(request.get("model", "")).startswith("mock/vlm-") and not any(
                isinstance(part, dict) and part.get("type") in ("image_url", "video_url")
                for message in request.get("messages", [])
                if isinstance(message.get("content"), list)
                for part in message["content"]):
            self.send_error(400, "VLM request without an image or video part")
            return
        if "response_format" in request:
            type(self).verdicts += 1
            weak = type(self).verdicts % 2 == 1
            content = json.dumps({
                "crux": "stub judge", "primary_rule": "SUP-1" if weak else "LIM-1",
                "capability_boundary": "supported" if weak else "unsupported",
                "p_solve": 0.9 if weak else 0.1})
        else:
            content = "ok"
        payload = json.dumps({
            "id": "mock",
            "object": "chat.completion",
            "created": 0,
            "model": request.get("model", "mock"),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                      "total_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):  # keep the CI log clean
        pass


def start_mock_upstream(env) -> ThreadingHTTPServer:
    """Serve a stub upstream on an ephemeral port the router container can
    reach. CI verifies routing mechanics and the composed VSS build; the
    real endpoint is the interactive notebook's default and needs no
    credential here."""
    server = ThreadingHTTPServer(("0.0.0.0", 0), _MockUpstreamHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    # CI runs the router with --network host so this loopback URL works from
    # inside the container. Container-to-host transports proved unreliable
    # across the runner fleet: host.docker.internal only writes /etc/hosts,
    # which the router's own resolver bypasses, and direct bridge-gateway
    # addressing is dropped by some runners' host firewalls. Loopback in a
    # shared network namespace has neither failure mode.
    env["ROUTER_NETWORK"] = "host"
    env["UPSTREAM_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
    env["ROUTER_TARGET_CAPABLE"] = "mock/capable"
    env["ROUTER_TARGET_EFFICIENT"] = "mock/efficient"
    env.setdefault("NVIDIA_API_KEY", "mock-ci-key")
    env.setdefault("UPSTREAM_API_KEY", "mock-ci-key")
    if _truthy(env.get("ROUTE_VLM")):
        env["ROUTER_VLM_JUDGE"] = "mock/vlm-judge"
        env["ROUTER_VLM_TARGET_CAPABLE"] = "mock/vlm-capable"
        env["ROUTER_VLM_TARGET_EFFICIENT"] = "mock/vlm-efficient"
        env.setdefault("ROUTER_GPU", "none")
    print(f"Mock upstream serving at {env['UPSTREAM_BASE_URL']}")
    return server


def _normalized_v1(url: str) -> str:
    base = url.strip().rstrip("/")
    return base if base.endswith("/v1") else f"{base}/v1"


def _probe(base: str, key: str, model: str) -> str:
    """One upstream probe. Returns \"ok\" or a short failure label."""
    url = f"{base}/chat/completions"
    headers = {"Content-Type": "application/json",
               "Authorization": f"Bearer {key}"}
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "ok"}],
        "max_tokens": 1,
    }).encode()
    request = urllib.request.Request(url, data=body, method="POST",
                                     headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=20):
            return "ok"
    except urllib.error.HTTPError as error:
        return f"http {error.code}"
    except urllib.error.URLError as error:
        return f"unreachable ({getattr(error.reason, 'strerror', None) or error.reason})"
    except OSError as error:
        return f"unreachable ({error})"


def select_targets(env) -> None:
    """Pick a key, endpoint, and two model ids that work together.

    Credentials differ in scope and hosts differ in reachability, so every
    combination is probed and the statuses are printed.
    """
    keys = [k for k in (env.get("NVIDIA_API_KEY", "").strip(),
                        env.get("UPSTREAM_KEY_FALLBACK", "").strip()) if k]
    keys = list(dict.fromkeys(keys))
    bases = list(dict.fromkeys(
        _normalized_v1(b) for b in (env.get("UPSTREAM_BASE_URL", "").strip(),
                                    _DEFAULT_UPSTREAM) if b))
    preferred = [
        value.strip()
        for value in (env.get("ROUTER_TARGET_CAPABLE", ""),
                      env.get("ROUTER_TARGET_EFFICIENT", ""),
                      *env.get("UPSTREAM_CANDIDATE_MODELS", "").split(","))
        if value.strip()
    ]
    candidates = list(dict.fromkeys((*preferred, *_CANDIDATE_TARGETS)))

    for key_index, key in enumerate(keys, start=1):
        for base in bases:
            selected = []
            for model in candidates:
                status = _probe(base, key, model)
                print(f"probe key{key_index} {base} {model}: {status}")
                if status == "ok":
                    selected.append(model)
                    if len(selected) == 2:
                        break
                elif status.startswith("unreachable"):
                    break  # host-level failure; same for every model
            if len(selected) == 2:
                env["UPSTREAM_API_KEY"] = key
                env["NVIDIA_API_KEY"] = key
                env["UPSTREAM_BASE_URL"] = base
                env["ROUTER_TARGET_CAPABLE"] = selected[0]
                env["ROUTER_TARGET_EFFICIENT"] = selected[1]
                print(f"Selected key{key_index} at {base}; "
                      f"targets: {selected[0]}, {selected[1]}")
                return
    raise RuntimeError(
        "no key/endpoint combination authorizes two upstream models; "
        "statuses above"
    )


def prepare_environment(env=None):
    """Map the CI environment to the notebook's native variables.

    Returns the mock upstream server when one was started, so the caller
    can keep it alive for the duration of the run.
    """
    e = env if env is not None else os.environ
    mock = None
    if e.get("MODEL_ROUTING_MOCK_UPSTREAM", "").strip().lower() in (
            "1", "true", "yes", "on"):
        mock = start_mock_upstream(e)
    else:
        key = (
            e.get("NVIDIA_API_KEY")
            or e.get("ANTHROPIC_API_KEY")
            or e.get("OPENAI_API_KEY")
            or ""
        ).strip()
        if not key:
            raise RuntimeError(
                "NVIDIA_API_KEY is required unless "
                "MODEL_ROUTING_MOCK_UPSTREAM is set"
            )
        e["NVIDIA_API_KEY"] = key
        select_targets(e)
    # Off the default port so a leftover local router cannot shadow the run;
    # torn down by default, but ROUTER_TEARDOWN=false keeps the router for a
    # NemoClaw step that runs next. The workflow's always-run cleanup step
    # removes the container afterwards either way.
    e.setdefault("ROUTER_PORT", "14000")
    e.setdefault("ROUTER_CONTAINER", "vss-model-router-ci")
    e["ROUTE_NEMOCLAW"] = "true"
    e.setdefault("ROUTER_TEARDOWN", "true")
    e.setdefault("MODEL_ROUTING_WORK_DIR", "/tmp/skill-eval/model-routing")
    return mock


def _cell_source(cell: dict) -> str:
    source = cell.get("source", "")
    return source if isinstance(source, str) else "".join(source)


def _code_cells(notebook: dict) -> list[str]:
    return [
        _cell_source(cell)
        for cell in notebook.get("cells", [])
        if cell.get("cell_type") == "code"
    ]


def _reject_non_plain_python(cells: list[str], name: str) -> None:
    """Refuse notebook-only syntax loudly instead of mis-executing it."""
    for index, source in enumerate(cells):
        for line in source.splitlines():
            stripped = line.lstrip()
            if stripped.startswith(("%", "!")):
                raise RuntimeError(
                    f"{name} cell {index} uses notebook-only syntax "
                    f"({stripped.split()[0]!r}); this adapter executes plain "
                    "Python cells only"
                )


def _parameterize(cells: list[str], name: str) -> list[str]:
    """Apply CI inputs to the in-memory cells without changing the source."""
    assignments = [
        "# Injected by the skill-eval notebook adapter; never persisted.",
        "import os as _skill_eval_os",
        *(
            f"{p} = _skill_eval_os.environ.get({p!r}, {p})"
            for p in _notebook_parameters()
        ),
    ]
    parameter_source = "\n".join(assignments)
    for index, source in enumerate(cells):
        if _DERIVED_SETTINGS_MARKER not in source:
            continue
        cells[index] = source.replace(
            _DERIVED_SETTINGS_MARKER,
            f"{parameter_source}\n\n{_DERIVED_SETTINGS_MARKER}",
            1,
        )
        return cells
    raise RuntimeError(f"Could not locate Derived settings in {name}")


def execute_notebook(path: Path, *, cwd: Path) -> str:
    """Run every code cell in order in one namespace; return combined stdout."""
    notebook = json.loads(path.read_text(encoding="utf-8"))
    cells = _code_cells(notebook)
    _reject_non_plain_python(cells, path.name)
    cells = _parameterize(cells, path.name)

    namespace: dict = {"__name__": "__main__"}
    captured = io.StringIO()

    class _Tee(io.TextIOBase):
        def write(self, text: str) -> int:  # stream to the CI log AND capture
            sys.__stdout__.write(text)
            captured.write(text)
            return len(text)

        def flush(self) -> None:
            sys.__stdout__.flush()

    previous_cwd = Path.cwd()
    os.chdir(cwd)
    try:
        for index, source in enumerate(cells):
            code = compile(source, f"{path.name}:cell-{index}", "exec")
            with redirect_stdout(_Tee()):
                try:
                    exec(code, namespace)  # noqa: S102 - checked-in notebook
                except Exception:
                    traceback.print_exc()
                    raise RuntimeError(
                        f"{path.name} failed in code cell {index}"
                    ) from None
    finally:
        os.chdir(previous_cwd)
    print(f"Executed {path.name} from beginning to end; outputs were not persisted.")
    return captured.getvalue()


def run_notebook(*, root: Path) -> None:
    path = root / NOTEBOOK_RELATIVE_PATH
    if not path.is_file():
        raise FileNotFoundError(f"Missing notebook: {path}")
    output = execute_notebook(path, cwd=root)
    markers = _READINESS_MARKERS + _vlm_markers() + (_teardown_marker(),)
    missing = [marker for marker in markers if marker not in output]
    if missing:
        raise RuntimeError(
            f"{path.name} completed without readiness marker(s): "
            + ", ".join(missing)
        )
    for line in output.splitlines():
        if any(marker in line for marker in markers):
            print(line)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)
    mock = prepare_environment()
    try:
        run_notebook(root=_repo_root())
    finally:
        if mock is not None:
            mock.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
