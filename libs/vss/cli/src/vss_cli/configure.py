# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""``vss configure`` -- resolve a deployment once, from one origin (SDD §4.0).

C1: take a base URL and discover which services the ingress exposes.
C2: record the result in ``~/.vss/config.json``.
C3: report reachability while doing it.

Not a command group: it has no job lifecycle, so ``run``/``status``/``get``/
``list`` would be meaningless. It is the bootstrap that makes the groups
usable, and it is the only command that works without an existing config.

Discovery is a probe, not a guess. Each known route is requested and recorded
only if the origin answers; a route the deployment does not expose is absent
from the config rather than present-but-broken, so the failure surfaces at
configure time with a URL attached instead of much later as a connection
error inside a search.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import datetime
import json
import os
from pathlib import Path
from typing import Any
from typing import NoReturn

import click

from . import config as config_mod
from .exits import Exit

#: A route counts as present only if its probe path answers. 404 means the
#: ingress has no such mapping -- verified against a live deployment, where an
#: unrouted ``/elasticsearch`` and a routed ``/api`` both answered 404 at their
#: roots while ``/elasticsearch/_cluster/health`` answered 404 and
#: ``/vst/api/v1/sensor/version`` answered 200. Auth challenges (401/403) do
#: prove a mapping, so they count as present.
_PRESENT_STATUSES = frozenset({200, 201, 204, 400, 401, 403, 405, 422})

_PROBE_TIMEOUT_SECONDS = 5.0


def _probe(base_url: str, probe_path: str, timeout: float) -> tuple[bool, str]:
    """Return (routed, detail) for one ingress route."""
    import httpx

    url = f"{base_url.rstrip('/')}{probe_path}"
    try:
        response = httpx.get(url, timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    routed = response.status_code in _PRESENT_STATUSES
    return routed, f"HTTP {response.status_code}"


def _lvs_readiness_reason(response: Any) -> str:
    """Extract a single-line ``message`` from an LVS JSON readiness error, if present."""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict):
        return ""
    message = payload.get("message")
    if not isinstance(message, str):
        return ""
    return " ".join(message.split())


def _lvs_readiness(endpoint: str, timeout: float) -> tuple[str, str]:
    """How ``<lvs>/v1/ready`` answers. Informational: a 503 is not route absence.

    The route itself is recorded on ``/v1/live`` (see ``INGRESS_SERVICES``).
    Readiness returns 503 both during startup and when a dependency such as
    RTVI VLM is unavailable, so report it as ``not ready`` (with any JSON
    ``message`` from LVS) rather than claiming warmup, while keeping the probe
    informational so startup does not fail the check or drop the service.
    Redirects are not followed so a 3xx login redirect cannot resolve to an
    unrelated HTTP 200 page.
    """
    import httpx

    url = f"{endpoint.rstrip('/')}/v1/ready"
    try:
        response = httpx.get(url, timeout=timeout, follow_redirects=False)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        return "not ready", f"{type(exc).__name__}: {exc}"
    if response.status_code == 200:
        return "ready", "HTTP 200"
    detail = f"HTTP {response.status_code}"
    if response.status_code == 503:
        reason = _lvs_readiness_reason(response)
        if reason:
            detail = f"{detail} ({reason})"
    return "not ready", detail


def _lvs_readiness_row(endpoint: object, timeout: float) -> str:
    """Format the informational ``lvs ready`` row for ``vss configure check``."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        detail = (
            "invalid endpoint (expected non-empty string URL)"
            if isinstance(endpoint, str)
            else f"invalid endpoint (expected string URL, got {type(endpoint).__name__})"
        )
        return f"  {'lvs ready':<14} {'not ready':<12} {endpoint!r}  {detail}"
    lvs_endpoint = endpoint.strip().rstrip("/")
    state, detail = _lvs_readiness(lvs_endpoint, timeout)
    return f"  {'lvs ready':<14} {state:<12} {lvs_endpoint}/v1/ready  {detail}"


#: Where a deployment reports its version. Served by the agent; see
#: services/agent/README.md for the contract and vss_core.version for how the
#: value is resolved deployment-side.
_VERSION_PATH = "/api/v1/version"


def _deployment_version(base_url: str, timeout: float) -> tuple[str | None, str]:
    """Return (version, detail) for the deployment's reported version.

    Probed on every ``check`` rather than recorded by ``configure``: a redeploy
    changes the version without changing the config, so a recorded value would
    be the one thing in the file guaranteed to go stale.

    A deployment that cannot report one is not an error here -- a lean stack
    without the agent, or an origin whose ingress does not route ``/api``, is a
    legitimate deployment. It is worth saying out loud, though, because the
    benchmark skills stop on exactly this and an operator should learn it from
    the prober rather than from an aborted benchmark.
    """
    import httpx

    try:
        response = httpx.get(f"{base_url.rstrip('/')}{_VERSION_PATH}", timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}: {exc}"

    if response.status_code == 404:
        return None, "HTTP 404 — no agent behind /api here, or a deployment predating the endpoint"
    if response.status_code == 503:
        return None, "HTTP 503 — the deployment is configured with no usable version"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code}"

    try:
        payload = response.json()
    except ValueError:
        return None, "the endpoint did not return JSON"
    if not isinstance(payload, dict) or not isinstance(payload.get("version"), str):
        return None, "the endpoint returned an unexpected payload"
    return str(payload["version"]), ""


def _describe(base_url: str, route: config_mod.ServiceRoute, timeout: float) -> list[str]:
    """Ask a service what it holds. Empty when it offers no introspection.

    The point of a descriptive config: model ids and index names are facts the
    backend already knows, so they are read from it rather than typed by a
    caller and allowed to drift.
    """
    import httpx

    if not route.describe:
        return []
    try:
        response = httpx.get(f"{base_url.rstrip('/')}{route.describe}", timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return []

    # OpenAI-style model list: {"data": [{"id": ...}]}
    if isinstance(payload, dict) and isinstance(payload.get("data"), list):
        return [str(item.get("id")) for item in payload["data"] if isinstance(item, dict) and item.get("id")]
    # Elasticsearch _cat: [{"index": ...}]
    if isinstance(payload, list):
        names = [str(item.get("index")) for item in payload if isinstance(item, dict) and item.get("index")]
        return sorted(n for n in names if not n.startswith("."))
    return []


_CHAT_COMPLETIONS_SUFFIX = "/chat/completions"
_OPENAI_VERSION_SUFFIX = "/v1"


def _vlm_root(url: str) -> str:
    """Reduce an OpenAI-style URL to the root ``vss vlm run`` appends ``/v1/...`` to.

    Endpoints are published as a bare host, an OpenAI ``base_url`` ending in
    ``/v1``, or the full ``/v1/chat/completions`` URL (Inference Hub's own
    sample); all three name the same server.
    """
    root = url.rstrip("/")
    root = root.removesuffix(_CHAT_COMPLETIONS_SUFFIX)
    return root.removesuffix(_OPENAI_VERSION_SUFFIX)


def _vlm_auth_headers() -> dict[str, str]:
    key = config_mod.vlm_api_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


@dataclass(frozen=True)
class _VlmEndpointProbe:
    """What ``<root>/v1/models`` said about a bare VLM endpoint."""

    status: int | None
    detail: str
    models: list[str]
    #: The endpoint answered with an OpenAI model list.
    ok: bool = False
    #: Backend the response identifies, or None when it does not.
    detected_backend: config_mod.VlmBackend | None = None
    #: The model list reports vLLM. Not acted on: RT-VLM may front a vLLM
    #: engine and answer the same way, and it rejects vLLM's request shape.
    reports_vllm: bool = False


def _probe_vlm_endpoint(root: str, timeout: float) -> _VlmEndpointProbe:
    """Ask a bare OpenAI-compatible server which models it serves."""
    import httpx

    try:
        response = httpx.get(f"{root}/v1/models", headers=_vlm_auth_headers(), timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        return _VlmEndpointProbe(None, f"{type(exc).__name__}: {exc}", [])
    detail = f"HTTP {response.status_code}"
    if response.status_code != 200:
        return _VlmEndpointProbe(response.status_code, detail, [])
    try:
        payload = response.json()
    except ValueError:
        return _VlmEndpointProbe(response.status_code, "not JSON", [])
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return _VlmEndpointProbe(response.status_code, "not an OpenAI model list", [])
    entries = [item for item in payload["data"] if isinstance(item, dict) and item.get("id")]
    # Inference Hub is a LiteLLM proxy and stamps every response with x-litellm-*.
    is_litellm = any(name.lower().startswith("x-litellm") for name in response.headers)
    return _VlmEndpointProbe(
        status=response.status_code,
        detail=detail,
        models=[str(item["id"]) for item in entries],
        ok=True,
        detected_backend="openai" if is_litellm else None,
        reports_vllm=any(item.get("owned_by") == "vllm" for item in entries),
    )


@click.group(name="configure", invoke_without_command=True)
@click.option("--base-url", help="Deployment origin or VLM endpoint, e.g. http://10.0.0.1:7777")
@click.option(
    "--timeout",
    type=click.FloatRange(0.1, 120.0),
    default=_PROBE_TIMEOUT_SECONDS,
    show_default=True,
    help="Per-route probe timeout in seconds.",
)
@click.pass_context
def configure(ctx: click.Context, base_url: str | None, timeout: float) -> None:
    """Resolve a VSS deployment from one origin and record it."""
    if ctx.invoked_subcommand is not None:
        return
    if not base_url:
        raise click.UsageError("--base-url is required (or use `vss configure show`)")

    # Without a scheme httpx refuses to build the request, so every route comes
    # back "absent" with an UnsupportedProtocol detail and the summary blames
    # the ingress -- pointing at the deployment when the fault is the argument.
    # Assume http and say so, rather than guessing silently or failing on
    # something whose intent is unambiguous. Checked on "://" and not urlparse:
    # urlparse reads "localhost:7777" as scheme "localhost", path "7777".
    if "://" not in base_url:
        base_url = f"http://{base_url}"
        click.echo(f"no scheme given, assuming {base_url}", err=True)

    services = _probe_ingress(base_url, timeout)

    # Read before anything is written: a file this CLI cannot read stops here
    # rather than being replaced by one without its memory and VLM policies.
    previous = _previous_deployment_or_exit()
    vlm = previous.vlm if previous is not None else None
    if services:
        base_url = base_url.rstrip("/")
    else:
        base_url = _vlm_root(base_url)
    endpoint_probe = _discover_vlm_endpoint(base_url, services, timeout)
    if endpoint_probe is not None:
        vlm = _apply_detected_backend(vlm, endpoint_probe.detected_backend)

    deployment = config_mod.Deployment(
        base_url=base_url,
        services=services,
        memory=previous.memory if previous is not None else None,
        vlm=vlm,
        written_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    # Resolved before saving so a malformed VSS_VLM_* variable fails without writing.
    effective_vlm = _effective_vlm_or_exit(deployment)
    path = config_mod.save(deployment)
    if deployment.is_direct_vlm:
        click.echo(f"wrote {path} (direct VLM endpoint, {len(services['rt_vlm'].models)} models)", err=True)
    else:
        click.echo(f"wrote {path} ({len(services)}/{len(config_mod.INGRESS_SERVICES)} services)", err=True)
    if endpoint_probe is not None:
        _report_vlm_endpoint(deployment, effective_vlm, endpoint_probe)
    if "rt_vlm" in services:
        _report_vlm_sampling(deployment, effective_vlm, path)
    _note_empty_search_indices(services)


def _probe_ingress(base_url: str, timeout: float) -> dict[str, config_mod.Service]:
    """Probe every known ingress route, report each, and return the routed services."""
    services: dict[str, config_mod.Service] = {}
    click.echo(f"probing {base_url}", err=True)
    for name, route in config_mod.INGRESS_SERVICES.items():
        ok, detail = _probe(base_url, route.probe, timeout)
        described = _describe(base_url, route, timeout) if ok else []
        if ok:
            services[name] = config_mod.Service(
                url=f"{base_url.rstrip('/')}{route.mount}",
                models=described if route.describes == "models" else [],
                indices=described if route.describes == "indices" else [],
            )
        note = f"{len(described)} {route.describes}" if described else ""
        click.echo(
            f"  {name:<14} {route.mount:<16} {'routed' if ok else 'absent':<7} {detail:<10} {note}",
            err=True,
        )
    return services


def _note_empty_search_indices(services: dict[str, config_mod.Service]) -> None:
    """Say so when Elasticsearch is routed but holds no search indices yet.

    What this file records about Elasticsearch is a snapshot, and indices are
    created by ingestion rather than by deployment. Configuring a freshly
    deployed stack therefore records zero indices, and the record stays empty
    until someone re-runs this -- while search still appears to work, because
    the runtime falls back to its built-in index names. Say so, rather than
    leaving a caller to discover it when a readiness check reads no indices
    out of a config that looks fine.
    """
    es = services.get("elasticsearch")
    if es is not None and not [i for i in es.indices if i.startswith("mdx-")]:
        click.echo(
            "note: elasticsearch is routed but holds no mdx-* search indices yet. "
            "They are created by ingestion, so re-run this command after ingesting "
            "video and before searching, or the recorded index list stays empty.",
            err=True,
        )


def _apply_detected_backend(
    vlm: config_mod.VlmConfig | None,
    detected: config_mod.VlmBackend | None,
) -> config_mod.VlmConfig | None:
    """Record a backend the endpoint identified, unless the caller chose one.

    ``VSS_VLM_BACKEND`` and a saved non-default backend both win. A saved
    ``rt_vlm`` is the default and is replaced: an endpoint that identifies as
    something else is not RT-VLM.
    """
    if detected is None or os.environ.get(config_mod.VLM_ENV["backend"], "").strip():
        return vlm
    if vlm is None:
        return config_mod.VlmConfig(backend=detected)
    if vlm.backend == "rt_vlm":
        return replace(vlm, backend=detected)
    return vlm


def _report_vlm_endpoint(
    deployment: config_mod.Deployment,
    effective: config_mod.VlmConfig | None,
    endpoint_probe: _VlmEndpointProbe | None,
) -> None:
    """Say which backend, model and credential `vss vlm run` will use on a bare endpoint."""
    _report_vlm_backend(deployment, effective, endpoint_probe)
    _report_vlm_model(deployment.services["rt_vlm"].models, effective.model if effective is not None else None)
    key_state = "set" if config_mod.vlm_api_key() else "unset"
    click.echo(f"  {'api key':<14} {config_mod.VLM_API_KEY_ENV} {key_state}", err=True)


def _vlm_backend_source(
    deployment: config_mod.Deployment,
    backend: str,
    detected: config_mod.VlmBackend | None,
) -> str:
    if os.environ.get(config_mod.VLM_ENV["backend"], "").strip():
        return config_mod.VLM_ENV["backend"]
    if detected == backend:
        return "identified by the endpoint"
    return "vss configure vlm" if deployment.vlm is not None else "default"


def _report_vlm_backend(
    deployment: config_mod.Deployment,
    effective: config_mod.VlmConfig | None,
    endpoint_probe: _VlmEndpointProbe | None,
) -> None:
    backend = effective.backend if effective is not None else "rt_vlm"
    detected = endpoint_probe.detected_backend if endpoint_probe else None
    source = _vlm_backend_source(deployment, backend, detected)
    click.echo(f"  {'backend':<14} {backend:<12} {source}", err=True)
    if endpoint_probe is not None and endpoint_probe.reports_vllm and backend != "vllm":
        click.echo(
            "note: the endpoint reports vLLM. If it is a standalone vLLM server rather than RT-VLM, "
            f"run `vss configure vlm --backend vllm` or export {config_mod.VLM_ENV['backend']}=vllm.",
            err=True,
        )
    elif source == "default":
        click.echo(
            f"note: backend {backend} is the default. If this endpoint is vLLM, a Cosmos Reason NIM or "
            "Inference Hub, run `vss configure vlm --backend vllm|cosmos-reason-nim|openai`.",
            err=True,
        )


def _report_vlm_model(models: list[str], chosen: str | None) -> None:
    if chosen:
        listed = "" if not models or chosen in models else " (not listed by the endpoint)"
        click.echo(f"  {'model':<14} {chosen}{listed}", err=True)
        return
    if len(models) == 1:
        click.echo(f"  {'model':<14} {models[0]} (the endpoint's only model)", err=True)
        return
    shown = ", ".join(models[:10]) + (", ..." if len(models) > 10 else "")
    click.echo(
        f"note: the endpoint lists {len(models)} models, so `vss vlm run` needs one chosen: "
        f"run `vss configure vlm --model <id>` or export {config_mod.VLM_ENV['model']}."
        + (f" Listed: {shown}" if models else ""),
        err=True,
    )


def _effective_vlm_or_exit(deployment: config_mod.Deployment) -> config_mod.VlmConfig | None:
    try:
        return config_mod.effective_vlm_config(deployment.vlm)
    except config_mod.ConfigError as error:
        click.echo(f"vss configure: VLM configuration error: {error}", err=True)
        raise SystemExit(int(Exit.CONFIGURATION)) from error


def _report_vlm_sampling(
    deployment: config_mod.Deployment,
    effective: config_mod.VlmConfig | None,
    path: Path,
) -> None:
    """Say which frame-sampling values `vss vlm run` will send, and where each came from.

    Unset values are not filled in: the VLM server's own sampling applies. That
    default can be as little as one frame per chunk, so an unset value is named
    rather than left for a caller to discover from a thin answer.
    """
    if effective is not None and effective.backend == "openai":
        _report_openai_sampling(effective)
        return
    click.echo("vlm sampling for `vss vlm run`:", err=True)
    environment_locked = config_mod.vlm_environment_locked()
    if environment_locked:
        click.echo(f"  {'locked':<14} {'true':<12} {config_mod.VLM_ENV['locked']}", err=True)
    unset: list[str] = []
    for name in config_mod.VLM_SAMPLING_FIELDS:
        value = getattr(effective, name) if effective is not None else None
        if value is None:
            unset.append(name)
            click.echo(f"  {name:<14} unset", err=True)
        else:
            source = _sampling_source(deployment, name, path, environment_locked=environment_locked)
            click.echo(f"  {name:<14} {value!s:<12} {source}", err=True)
    if unset:
        _note_unset_sampling(unset)


def _report_openai_sampling(effective: config_mod.VlmConfig) -> None:
    configured = [name for name in config_mod.VLM_SAMPLING_FIELDS if getattr(effective, name) is not None]
    ignored = f" ({', '.join(configured)} configured but ignored)" if configured else ""
    click.echo(
        "vlm sampling for `vss vlm run`: not sent -- the openai backend sends a plain chat "
        f"completion, so the endpoint's own sampling applies{ignored}.",
        err=True,
    )


def _note_unset_sampling(unset: list[str]) -> None:
    variables = ", ".join(config_mod.VLM_ENV[name] for name in unset)
    flags = " ".join(f"--{name.replace('_', '-')} <value>" for name in unset)
    click.echo(
        f"note: {', '.join(unset)} unset, so the VLM server's own sampling applies "
        "(RT-VLM deployments may default to one frame per chunk). "
        f"To set them, export {variables} or run `vss configure vlm {flags}`.",
        err=True,
    )


def _sampling_source(deployment: config_mod.Deployment, name: str, path: Path, *, environment_locked: bool) -> str:
    """Where a set sampling value came from: the saved policy or its environment variable."""
    environment_name = config_mod.VLM_ENV[name]
    # Under VSS_VLM_LOCKED=true a value the environment sets wins over the saved one.
    environment_wins = environment_locked and bool(os.environ.get(environment_name, "").strip())
    saved = deployment.vlm is not None and getattr(deployment.vlm, name) is not None
    return f"{path} (vss configure vlm)" if saved and not environment_wins else environment_name


def _previous_deployment_or_exit() -> config_mod.Deployment | None:
    """The recorded deployment whose memory and VLM policies a re-probe keeps.

    None only when there is no file. A file that exists but cannot be read --
    corrupt, from another version, or carrying settings this CLI no longer has
    -- stops `configure` before it writes: treating it as absent would replace
    it with one that silently drops those policies.
    """
    if not config_mod.config_path().is_file():
        return None
    try:
        return config_mod.load()
    except config_mod.ConfigError as error:
        click.echo(
            f"vss configure: cannot read the existing {config_mod.config_path()}: {error}. "
            "Nothing was written. Fix the file, or move it aside to start over.",
            err=True,
        )
        raise SystemExit(int(Exit.CONFIGURATION)) from error


def _discover_vlm_endpoint(
    base_url: str,
    services: dict[str, config_mod.Service],
    timeout: float,
) -> _VlmEndpointProbe | None:
    """Look for an OpenAI-compatible VLM at the origin itself when no `/rtvi-vlm` route serves one.

    A bare model server (vLLM, NIM, RT-VLM's own port, Inference Hub) is one
    case; a partial stack -- VIOS and Elasticsearch behind the ingress, vLLM at
    its root -- is the other. Found, it becomes the `rt_vlm` service at the
    origin. Not found is fatal only when the origin answered nothing else.
    """
    if "rt_vlm" in services:
        return None
    endpoint_probe = _probe_vlm_endpoint(base_url, timeout)
    click.echo(f"  {'vlm endpoint':<14} {'/v1/models':<16} {endpoint_probe.detail}", err=True)
    if endpoint_probe.ok:
        services["rt_vlm"] = config_mod.Service(url=base_url, models=endpoint_probe.models)
        return endpoint_probe
    if endpoint_probe.status in (401, 403):
        if config_mod.vlm_api_key() is None:
            message = (
                f"{base_url}/v1/models answered {endpoint_probe.detail}: the endpoint needs an API key. "
                f"Export {config_mod.VLM_API_KEY_ENV} and re-run."
            )
        else:
            message = f"{base_url}/v1/models rejected {config_mod.VLM_API_KEY_ENV} ({endpoint_probe.detail})."
        if not services:
            raise click.ClickException(message)
        click.echo(f"note: no VLM recorded. {message}", err=True)
        return None
    if not services:
        raise click.ClickException(
            f"{base_url} exposed none of the expected routes "
            f"({', '.join(r.mount for r in config_mod.INGRESS_SERVICES.values())}) "
            f"and is not an OpenAI-compatible VLM endpoint (/v1/models: {endpoint_probe.detail}). "
            f"Check the origin and that the ingress or model server is up."
        )
    return None


def _memory_config_error(message: str) -> NoReturn:
    click.echo(f"vss configure memory: configuration error: {message}", err=True)
    raise SystemExit(int(Exit.CONFIGURATION))


def _memory_backend_error(message: str) -> NoReturn:
    click.echo(f"vss configure memory: backend unreachable: {message}", err=True)
    raise SystemExit(int(Exit.BACKEND_UNREACHABLE))


def _embedding_probe_error(error: BaseException) -> NoReturn:
    message = str(error)
    if "environment variable" in message or "authentication failed" in message or "authorization failed" in message:
        click.echo(f"vss configure memory: embedding credential error: {message}", err=True)
        raise SystemExit(int(Exit.CONFIGURATION))
    if "dimension" in message:
        click.echo(f"vss configure memory: embedding dimension error: {message}", err=True)
        raise SystemExit(int(Exit.CONFIGURATION))
    if "response" in message or "JSON" in message:
        click.echo(f"vss configure memory: malformed embedding response: {message}", err=True)
        raise SystemExit(int(Exit.BACKEND_UNREACHABLE))
    _memory_backend_error(message)


def _load_memory_deployment() -> config_mod.Deployment:
    try:
        return config_mod.load()
    except config_mod.ConfigError as error:
        _memory_config_error(str(error))
        raise AssertionError("unreachable") from error


def _require_memory_config(deployment: config_mod.Deployment) -> config_mod.MemoryConfig:
    memory_config = deployment.memory
    if memory_config is None:
        _memory_config_error(
            "memory is not configured; run `vss configure memory --enable --backend elasticsearch --index vss-memory`"
        )
    return memory_config


def _check_memory_backend(
    deployment: config_mod.Deployment,
    memory_config: config_mod.MemoryConfig,
    *,
    timeout: float = _PROBE_TIMEOUT_SECONDS,
) -> str:
    """Read Elasticsearch indices without creating or changing records."""
    import httpx

    endpoint = deployment.endpoint_or_none("elasticsearch")
    if not endpoint:
        _memory_config_error(
            "the configured deployment exposes no Elasticsearch route; "
            f"run `vss configure --base-url {deployment.base_url}` after exposing Elasticsearch"
        )
    try:
        response = httpx.get(
            f"{endpoint.rstrip('/')}/_cat/indices?h=index&format=json",
            timeout=timeout,
        )
        response.raise_for_status()
    except httpx.HTTPError as error:
        _memory_backend_error(
            f"Elasticsearch at {endpoint} did not answer; check the service, then run `vss configure memory check` ({error})"
        )
    return f"Elasticsearch reachable at {endpoint}; authoritative index={memory_config.index}"


def _probe_embedding(embedding: config_mod.EmbeddingConfig) -> tuple[int, str | None]:
    from vss_core.memory import EmbeddingProviderError
    from vss_core.memory import OpenAICompatibleEmbeddingProvider

    assert embedding.endpoint is not None
    assert embedding.model is not None
    provider = OpenAICompatibleEmbeddingProvider(
        endpoint=embedding.endpoint,
        model=embedding.model,
        dimensions=embedding.dimensions,
        timeout_seconds=embedding.timeout_seconds,
        batch_size=embedding.batch_size,
        api_key_env=embedding.api_key_env,
        query_input_type=embedding.query_input_type,
        document_input_type=embedding.document_input_type,
    )
    try:
        vector = provider.embed_query("VSS memory embedding health check")
    except EmbeddingProviderError as error:
        _embedding_probe_error(error)
    finally:
        provider.close()
    return len(vector), provider.resolved_model


def _check_embedding_backend(
    deployment: config_mod.Deployment,
    memory_config: config_mod.MemoryConfig,
) -> tuple[str, str]:
    """Probe one embedding and inspect the companion mapping without mutation."""
    import httpx

    from vss_core.memory.backends.elasticsearch_embeddings import EMBEDDING_SCHEMA
    from vss_core.memory.backends.elasticsearch_embeddings import IMPLEMENTATION_VERSION
    from vss_core.memory.embeddings import CANONICAL_SEARCHABLE_TEXT_VERSION
    from vss_core.memory.embeddings import SIMILARITY
    from vss_core.memory.embeddings import embedding_endpoint_identity

    embedding = memory_config.embeddings
    dimensions, resolved_model = _probe_embedding(embedding)
    resolved_detail = f"; resolved_model={resolved_model}" if resolved_model is not None else ""
    probe_detail = (
        f"Embedding endpoint reachable; provider={embedding.provider}; target={embedding.model}; "
        f"dimensions={dimensions}{resolved_detail}"
    )

    endpoint = deployment.endpoint_or_none("elasticsearch")
    if not endpoint:
        _memory_config_error("cannot inspect the embedding index because the deployment exposes no Elasticsearch route")
    mapping_url = f"{endpoint.rstrip('/')}/{embedding.index}/_mapping"
    try:
        response = httpx.get(mapping_url, timeout=embedding.timeout_seconds)
    except httpx.HTTPError as error:
        _memory_backend_error(f"could not inspect companion embedding index mapping ({type(error).__name__})")
    if response.status_code == 404:
        return probe_detail, (
            f"Companion embedding index {embedding.index} is missing; it will be created lazily "
            "on the first embedding write or backfill"
        )
    try:
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as error:
        _memory_backend_error(f"could not inspect companion embedding index mapping ({type(error).__name__})")
    index_mapping = payload.get(embedding.index) if isinstance(payload, dict) else None
    mappings = index_mapping.get("mappings") if isinstance(index_mapping, dict) else None
    properties = mappings.get("properties") if isinstance(mappings, dict) else None
    vector_mapping = properties.get("vector") if isinstance(properties, dict) else None
    metadata = mappings.get("_meta") if isinstance(mappings, dict) else None
    assert embedding.endpoint is not None
    expected_metadata = {
        "schema": EMBEDDING_SCHEMA,
        "implementation_version": IMPLEMENTATION_VERSION,
        "provider": embedding.provider,
        "model_target": embedding.model,
        "dimensions": dimensions,
        "canonical_text_version": CANONICAL_SEARCHABLE_TEXT_VERSION,
        "similarity": SIMILARITY,
        "endpoint_identity": embedding_endpoint_identity(embedding.endpoint),
    }
    if (
        not isinstance(vector_mapping, dict)
        or vector_mapping.get("type") != "dense_vector"
        or vector_mapping.get("dims") != dimensions
        or vector_mapping.get("similarity") != "cosine"
        or not isinstance(metadata, dict)
        or any(metadata.get(key) != value for key, value in expected_metadata.items())
    ):
        _memory_config_error(
            f"Embedding index {embedding.index!r} was created for a different model, provider, "
            "vector dimension, or canonical text version. Configure a new `--embedding-index` "
            "and run `vss memory embeddings backfill`."
        )
    return probe_detail, f"Companion embedding index mapping is compatible: {embedding.index}"


@configure.group(name="memory", invoke_without_command=True)
@click.option("--enable/--disable", "enabled", default=None, help="Enable or disable the memory subsystem.")
@click.option("--backend", default=None, help="Authoritative structured-memory backend (elasticsearch only).")
@click.option("--index", default=None, help="Authoritative Elasticsearch memory index.")
@click.option(
    "--persist-by-default/--no-persist-by-default",
    default=None,
    help="Whether job-producing commands persist automatically.",
)
@click.option("--markdown/--no-markdown", "markdown_enabled", default=None, help="Enable the Markdown cache sink.")
@click.option("--harness", default=None, help="Markdown memory harness (openclaw only).")
@click.option("--workspace", default=None, help="Absolute OpenClaw workspace path.")
@click.option(
    "--write-notes-by-default/--no-write-notes-by-default",
    default=None,
    help="Whether persisted jobs write compact Markdown notes by default.",
)
@click.option("--embeddings/--no-embeddings", "embeddings_enabled", default=None, help="Enable derived embeddings.")
@click.option(
    "--embedding-provider",
    type=click.Choice(["openclaw_gateway", "openai_compatible"]),
    default=None,
    help="Embedding endpoint profile.",
)
@click.option("--embedding-endpoint", default=None, help="OpenAI-compatible embedding base URL.")
@click.option("--embedding-model", default=None, help="OpenClaw agent target or custom embedding model.")
@click.option("--embedding-dimensions", type=int, default=None, help="Expected embedding vector dimensions.")
@click.option("--embedding-index", default=None, help="Companion Elasticsearch vector index.")
@click.option(
    "--embedding-timeout-seconds",
    "--embedding-timeout",
    "embedding_timeout_seconds",
    type=float,
    default=None,
    help="Embedding request timeout in seconds.",
)
@click.option("--embedding-batch-size", type=int, default=None, help="Maximum passage embeddings per request.")
@click.option("--embedding-api-key-env", default=None, help="Environment variable containing a Bearer token.")
@click.option("--no-embedding-auth", is_flag=True, help="Do not send a Bearer token to the embedding endpoint.")
@click.option("--embedding-query-input-type", default=None, help="Optional input_type for query embeddings.")
@click.option("--embedding-document-input-type", default=None, help="Optional input_type for document embeddings.")
@click.option(
    "--retrieval-mode",
    type=click.Choice(["keyword", "semantic", "hybrid"]),
    default=None,
    help="Preferred static memory retrieval mode.",
)
@click.option("--semantic-candidate-count", type=int, default=None, help="Semantic candidates before ranking.")
@click.option("--rrf-rank-constant", type=int, default=None, help="Reciprocal rank fusion constant.")
@click.pass_context
def configure_memory(
    ctx: click.Context,
    enabled: bool | None,
    backend: str | None,
    index: str | None,
    persist_by_default: bool | None,
    markdown_enabled: bool | None,
    harness: str | None,
    workspace: str | None,
    write_notes_by_default: bool | None,
    embeddings_enabled: bool | None,
    embedding_provider: str | None,
    embedding_endpoint: str | None,
    embedding_model: str | None,
    embedding_dimensions: int | None,
    embedding_index: str | None,
    embedding_timeout_seconds: float | None,
    embedding_batch_size: int | None,
    embedding_api_key_env: str | None,
    no_embedding_auth: bool,
    embedding_query_input_type: str | None,
    embedding_document_input_type: str | None,
    retrieval_mode: str | None,
    semantic_candidate_count: int | None,
    rrf_rank_constant: int | None,
) -> None:
    """Configure static VSS memory infrastructure and persistence policy."""
    if ctx.invoked_subcommand is not None:
        return
    deployment = _load_memory_deployment()
    current = deployment.memory or config_mod.MemoryConfig()
    current_markdown = current.markdown
    current_embeddings = current.embeddings
    current_retrieval = current.retrieval
    if embedding_api_key_env is not None and no_embedding_auth:
        _memory_config_error("cannot combine `--embedding-api-key-env` with `--no-embedding-auth`")
    requested_provider = embedding_provider
    if embeddings_enabled is True and requested_provider is None:
        requested_provider = "openclaw_gateway"
    if requested_provider is not None and (
        requested_provider != current_embeddings.provider or embeddings_enabled is True
    ):
        embedding_base = config_mod.EmbeddingConfig.for_provider(
            requested_provider,
            enabled=current_embeddings.enabled if embeddings_enabled is None else embeddings_enabled,
        )
    else:
        embedding_base = current_embeddings
    candidate = config_mod.MemoryConfig(
        enabled=current.enabled if enabled is None else enabled,
        backend=current.backend if backend is None else backend,
        index=current.index if index is None else index,
        persist_by_default=current.persist_by_default if persist_by_default is None else persist_by_default,
        markdown=config_mod.MarkdownMemoryConfig(
            enabled=current_markdown.enabled if markdown_enabled is None else markdown_enabled,
            harness=current_markdown.harness if harness is None else harness,
            workspace=current_markdown.workspace if workspace is None else workspace,
            write_by_default=current_markdown.write_by_default
            if write_notes_by_default is None
            else write_notes_by_default,
        ),
        introspection=current.introspection,
        embeddings=config_mod.EmbeddingConfig(
            enabled=embedding_base.enabled if embeddings_enabled is None else embeddings_enabled,
            provider=embedding_base.provider if embedding_provider is None else embedding_provider,
            endpoint=embedding_base.endpoint if embedding_endpoint is None else embedding_endpoint,
            model=embedding_base.model if embedding_model is None else embedding_model,
            dimensions=embedding_base.dimensions if embedding_dimensions is None else embedding_dimensions,
            index=embedding_base.index if embedding_index is None else embedding_index,
            timeout_seconds=embedding_base.timeout_seconds
            if embedding_timeout_seconds is None
            else embedding_timeout_seconds,
            batch_size=embedding_base.batch_size if embedding_batch_size is None else embedding_batch_size,
            api_key_env=None
            if no_embedding_auth
            else embedding_base.api_key_env
            if embedding_api_key_env is None
            else embedding_api_key_env,
            query_input_type=embedding_base.query_input_type
            if embedding_query_input_type is None
            else embedding_query_input_type,
            document_input_type=embedding_base.document_input_type
            if embedding_document_input_type is None
            else embedding_document_input_type,
        ),
        retrieval=config_mod.RetrievalConfig(
            mode=current_retrieval.mode if retrieval_mode is None else retrieval_mode,
            candidate_count=current_retrieval.candidate_count
            if semantic_candidate_count is None
            else semantic_candidate_count,
            rrf_rank_constant=current_retrieval.rrf_rank_constant if rrf_rank_constant is None else rrf_rank_constant,
        ),
    )
    try:
        candidate.validate()
        if candidate.embeddings.enabled and candidate.embeddings.dimensions is None:
            dimensions, resolved_model = _probe_embedding(candidate.embeddings)
            candidate = replace(
                candidate,
                embeddings=replace(candidate.embeddings, dimensions=dimensions),
            )
            resolved_detail = f" (endpoint reported {resolved_model})" if resolved_model is not None else ""
            click.echo(f"discovered embedding dimensions: {dimensions}{resolved_detail}", err=True)
        path = config_mod.save(replace(deployment, memory=candidate))
    except config_mod.ConfigError as error:
        _memory_config_error(str(error))
    click.echo(f"wrote memory configuration to {path}", err=True)


@configure_memory.command(name="introspection")
@click.option("--enable/--disable", "enabled", default=None, help="Enable or disable memory introspection.")
@click.option("--judge-endpoint", help="OpenAI-compatible text-judge base URL.")
@click.option("--judge-model", help="API-facing text-judge model (default: openclaw/default on first setup).")
@click.option("--judge-backend-model", help="Optional OpenClaw backend model sent as x-openclaw-model.")
@click.option("--clear-judge-backend-model", is_flag=True, help="Remove the OpenClaw backend-model override.")
@click.option("--judge-api-key-env", help="Environment variable containing the text-judge Bearer token.")
@click.option("--clear-judge-api-key-env", is_flag=True, help="Remove the text-judge credential environment name.")
@click.option("--judge-criteria", help="Inline memory-sufficiency criteria.")
@click.option(
    "--judge-criteria-file",
    type=click.Path(path_type=Path, exists=True, dir_okay=False, readable=True),
    help="UTF-8 file whose contents become the memory-sufficiency criteria.",
)
def configure_memory_introspection(
    enabled: bool | None,
    judge_endpoint: str | None,
    judge_model: str | None,
    judge_backend_model: str | None,
    clear_judge_backend_model: bool,
    judge_api_key_env: str | None,
    clear_judge_api_key_env: bool,
    judge_criteria: str | None,
    judge_criteria_file: Path | None,
) -> None:
    """Configure the text LLM used to judge and synthesize introspection."""
    if judge_backend_model is not None and clear_judge_backend_model:
        raise click.UsageError("cannot combine --judge-backend-model with --clear-judge-backend-model")
    if judge_api_key_env is not None and clear_judge_api_key_env:
        raise click.UsageError("cannot combine --judge-api-key-env with --clear-judge-api-key-env")
    if judge_criteria is not None and judge_criteria_file is not None:
        raise click.UsageError("cannot combine --judge-criteria with --judge-criteria-file")

    deployment = _load_memory_deployment()
    current_memory = deployment.memory or config_mod.MemoryConfig()
    current_introspection = current_memory.introspection
    current_judge = current_introspection.judge if current_introspection is not None else None
    if current_introspection is None and enabled is False:
        _memory_config_error(
            "memory introspection is not configured; "
            "run `vss configure memory introspection --enable --judge-endpoint <url>` first"
        )
    if current_judge is None and judge_endpoint is None:
        raise click.UsageError("--judge-endpoint is required on first introspection configuration")

    criteria = judge_criteria
    if judge_criteria_file is not None:
        try:
            criteria = judge_criteria_file.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as error:
            _memory_config_error(f"cannot read introspection judge criteria file {judge_criteria_file}: {error}")

    candidate_judge = config_mod.IntrospectionJudgeConfig(
        endpoint=judge_endpoint if judge_endpoint is not None else current_judge.endpoint,  # type: ignore[union-attr]
        model=(
            judge_model
            if judge_model is not None
            else current_judge.model
            if current_judge is not None
            else "openclaw/default"
        ),
        backend_model=(
            None
            if clear_judge_backend_model
            else judge_backend_model
            if judge_backend_model is not None
            else current_judge.backend_model
            if current_judge is not None
            else None
        ),
        api_key_env=(
            None
            if clear_judge_api_key_env
            else judge_api_key_env
            if judge_api_key_env is not None
            else current_judge.api_key_env
            if current_judge is not None
            else None
        ),
        criteria_prompt=(
            criteria
            if criteria is not None
            else current_judge.criteria_prompt
            if current_judge is not None
            else config_mod.DEFAULT_INTROSPECTION_CRITERIA_PROMPT
        ),
    )
    candidate = replace(
        current_memory,
        introspection=config_mod.IntrospectionMemoryConfig(
            judge=candidate_judge,
            enabled=(
                current_introspection.enabled
                if enabled is None and current_introspection is not None
                else True
                if enabled is None
                else enabled
            ),
        ),
    )
    try:
        candidate.validate()
        path = config_mod.save(replace(deployment, memory=candidate))
    except config_mod.ConfigError as error:
        _memory_config_error(str(error))
    click.echo(f"wrote introspection judge configuration to {path}", err=True)


@configure_memory.command(name="show")
def show_memory() -> None:
    """Print only the effective static memory configuration."""
    deployment = _load_memory_deployment()
    memory_config = _require_memory_config(deployment)
    click.echo(json.dumps(memory_config.to_json(), indent=2))


@configure_memory.command(name="check")
def check_memory() -> None:
    """Validate static memory policy and read-only backend reachability."""
    deployment = _load_memory_deployment()
    memory_config = _require_memory_config(deployment)
    try:
        memory_config.validate()
    except config_mod.ConfigError as error:
        _memory_config_error(str(error))
    if not memory_config.enabled:
        _memory_config_error("memory is disabled; run `vss configure memory --enable`")
    click.echo(_check_memory_backend(deployment, memory_config))
    introspection = memory_config.introspection
    if introspection is None:
        click.echo("Introspection not configured")
    elif introspection.enabled:
        click.echo(f"Introspection enabled; judge target={introspection.judge.model}")
    else:
        click.echo(f"Introspection disabled; preserved judge target={introspection.judge.model}")
    if memory_config.embeddings.enabled:
        embedding_probe, mapping_probe = _check_embedding_backend(deployment, memory_config)
        click.echo(embedding_probe)
        click.echo(mapping_probe)
    if memory_config.markdown.enabled:
        try:
            from vss_core.memory import OpenClawDailyNoteStore

            OpenClawDailyNoteStore(memory_config.markdown.workspace or "")
        except (ImportError, ValueError) as error:
            _memory_config_error(
                f"Markdown memory workspace is invalid; re-run `vss configure memory --workspace /absolute/path` ({error})"
            )
        click.echo(f"OpenClaw Markdown cache enabled at {memory_config.markdown.workspace}/memory/YYYY-MM-DD-vss.md")


def _vlm_config_error(message: str) -> NoReturn:
    """Report a VLM policy/config-file failure using the stable CLI contract."""
    click.echo(f"vss configure vlm: configuration error: {message}", err=True)
    raise SystemExit(int(Exit.CONFIGURATION))


@configure.command("vlm")
@click.option(
    "--backend",
    type=click.Choice(["rt-vlm", "vllm", "cosmos-reason-nim", "openai"]),
    help="VLM request backend; openai is a plain chat completion (Inference Hub).",
)
@click.option("--model", help="Model id to request; required when the endpoint lists several.")
@click.option("--timeout", type=click.IntRange(1, 3600), help="VLM HTTP timeout in seconds.")
@click.option("--temperature", type=click.FloatRange(0, 1), help="VLM sampling temperature.")
@click.option("--max-tokens", type=click.IntRange(1, 1_000_000), help="Maximum generated tokens.")
@click.option("--seed", type=click.IntRange(1, 2**32 - 1), help="Sampling seed.")
@click.option(
    "--enable-reasoning/--disable-reasoning",
    default=None,
    help="Enable or disable VLM reasoning output.",
)
@click.option(
    "--chunk-duration",
    type=click.IntRange(0, 3600),
    help="Video chunk duration in seconds; 0 disables chunking.",
)
@click.option("--fps", type=click.FloatRange(min=0, min_open=True, max=256), help="Frames sampled per second.")
@click.option(
    "--max-frames",
    type=click.IntRange(1, 2**31 - 1),
    help="Upper bound on frames sent to the model; the backend applies it.",
)
@click.option(
    "--total-pixels",
    type=click.IntRange(1, 2**31 - 1),
    help="Whole-clip pixel budget (Qwen3-VL family), about 2048 pixels per vision token.",
)
@click.option("--lock/--unlock", "locked", default=None, help="Reject or allow per-call overrides.")
@click.option("--reset", is_flag=True, help="Remove the VLM policy and restore CLI/backend defaults.")
def configure_vlm(
    backend: str | None,
    model: str | None,
    timeout: int | None,
    temperature: float | None,
    max_tokens: int | None,
    seed: int | None,
    enable_reasoning: bool | None,
    chunk_duration: int | None,
    fps: float | None,
    max_frames: int | None,
    total_pixels: int | None,
    locked: bool | None,
    reset: bool,
) -> None:
    """Configure reusable defaults for ``vss vlm run``."""
    try:
        deployment = config_mod.load()
    except config_mod.ConfigError as exc:
        _vlm_config_error(str(exc))

    options = {
        "backend": backend.replace("-", "_") if backend is not None else None,
        "model": model,
        "timeout": timeout,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "seed": seed,
        "enable_reasoning": enable_reasoning,
        "chunk_duration": chunk_duration,
        "fps": fps,
        "max_frames": max_frames,
        "total_pixels": total_pixels,
        "locked": locked,
    }
    requested = {name: value for name, value in options.items() if value is not None}
    if (requested or reset) and config_mod.vlm_environment_locked():
        # Reset too: deleting the saved policy changes the settings the
        # environment does not set, which the lock covers as well.
        _vlm_config_error(
            f"{config_mod.VLM_ENV['locked']}=true: the environment fixes this policy. "
            "Unset it before changing or resetting the saved policy."
        )
    if reset:
        if requested:
            raise click.UsageError("cannot combine --reset with VLM policy options")
        path = config_mod.save(replace(deployment, vlm=None))
        click.echo(f"removed VLM request policy from {path}", err=True)
        return

    current = config_mod.effective_vlm_config(deployment.vlm) or config_mod.VlmConfig()
    if not requested:
        click.echo(json.dumps(current.to_json(), indent=2))
        return

    try:
        # Supplied options over the current policy; everything else is kept.
        policy = config_mod.VlmConfig.from_json(current.to_json() | requested)
    except config_mod.ConfigError as exc:
        _vlm_config_error(str(exc))
    path = config_mod.save(replace(deployment, vlm=policy))
    click.echo(f"wrote VLM request policy to {path}", err=True)


@configure.command("show")
def show() -> None:
    """Print the recorded deployment."""
    try:
        deployment = config_mod.load()
    except config_mod.ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(json.dumps(deployment.to_json(), indent=2))


def _command_availability(deployment: config_mod.Deployment) -> list[tuple[str, bool, str]]:
    """Which command groups this deployment can actually serve.

    Requirements are static per action, and what the deployment exposes is
    already recorded, so this needs no probe. It exists because neither half
    is useful alone: `configure show` says what you have, `--help` says what a
    command needs, and nobody wants to do the join by hand.
    """
    from . import plugins

    # A group's requirements are unioned across its actions on purpose: a
    # partially-available group is a trap. `search` reporting "available"
    # because one retrieval path happens to work invites a caller to use the
    # group and fail on the path they actually wanted. Available means the
    # whole surface is.
    rows: list[tuple[str, bool, str]] = []
    for ref in plugins.discover():
        try:
            spec = plugins.load(ref.name)
        except Exception:
            continue
        requires: set[str] = set()
        for action in getattr(spec, "actions", ()) or ():
            requires |= set(getattr(action, "requires", frozenset()))
        requires |= set(getattr(spec, "requires", frozenset()) or frozenset())
        # A group declaring nothing -- `configure` itself -- always works.
        missing = sorted(r for r in requires if not deployment.has(r))
        rows.append((ref.name, not missing, ", ".join(sorted(requires)) if requires else "-"))
        if missing:
            rows[-1] = (ref.name, False, f"needs {', '.join(missing)}")
    return sorted(rows)


def _recheck_service(base_url: str, name: str, service: config_mod.Service) -> tuple[bool, str | None]:
    """Re-probe one recorded service the way `configure` found it; detail None means skip it."""
    if name == "rt_vlm" and service.url.rstrip("/") == base_url.rstrip("/"):
        # Found at the origin's own /v1/models, not behind /rtvi-vlm.
        endpoint_probe = _probe_vlm_endpoint(base_url, _PROBE_TIMEOUT_SECONDS)
        return endpoint_probe.ok, endpoint_probe.detail
    route = config_mod.INGRESS_SERVICES.get(name)
    if route is None:
        return True, None
    return _probe(base_url, route.probe, _PROBE_TIMEOUT_SECONDS)


@configure.command("check")
def check() -> None:
    """Re-probe the recorded deployment and report drift (C3).

    A config records what was true when it was written. This is the cheap way
    to find out that it no longer is -- the failure mode a cached config
    introduces, and the reason the file carries ``written_at``.
    """
    try:
        deployment = config_mod.load()
    except config_mod.ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"configured {deployment.written_at or 'unknown'} against {deployment.base_url}", err=True)
    stale = _recheck_services(deployment)
    # Readiness is informational. A 503 can mean startup or an unavailable
    # dependency, not a missing route, so it must not mark the check stale.
    if deployment.has("lvs"):
        click.echo(_lvs_readiness_row(deployment.endpoint("lvs"), _PROBE_TIMEOUT_SECONDS))
    if not deployment.is_direct_vlm:
        # A bare endpoint has no agent behind it to report a version.
        version, version_detail = _deployment_version(deployment.base_url, _PROBE_TIMEOUT_SECONDS)
        click.echo(f"  {'version':<14} {version if version else 'not reported':<12}  {version_detail}".rstrip())
    _print_command_availability(deployment)
    if stale:
        raise SystemExit(int(Exit.BACKEND_UNREACHABLE))


def _recheck_services(deployment: config_mod.Deployment) -> bool:
    """Re-probe and report every recorded service; True when any no longer answers."""
    stale = False
    for name, service in sorted(deployment.services.items()):
        ok, detail = _recheck_service(deployment.base_url, name, service)
        if detail is None:
            continue
        click.echo(f"  {name:<14} {'ok' if ok else 'UNREACHABLE':<12} {service.url}  {detail}")
        stale = stale or not ok
    return stale


def _print_command_availability(deployment: config_mod.Deployment) -> None:
    rows = _command_availability(deployment)
    if not rows:
        return
    click.echo("", err=True)
    click.echo("commands:")
    for name, ok, detail in rows:
        click.echo(f"  {name:<14} {'available' if ok else 'unavailable':<12} {detail}")


class _ConfigureGroup:
    """Plugin spec so ``configure`` mounts through the published contract."""

    api_version = 1
    name = "configure"
    summary = "Resolve and record a VSS deployment"

    def cli(self) -> Any:
        return configure


CONFIGURE = _ConfigureGroup()

__all__ = ["CONFIGURE", "configure"]
