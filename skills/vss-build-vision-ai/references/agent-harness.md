# Agent Harness

- [Model](#model)
- [Connecting the Web UI to the sandbox](#connecting-the-web-ui-to-the-sandbox)
- [The harness is never a service key](#the-harness-is-never-a-service-key)
- [What removing the agent implies](#what-removing-the-agent-implies)
- [Ordering](#ordering)
- [Prerequisites](#prerequisites)
- [Harness model and provider](#harness-model-and-provider)
- [Bring-up](#bring-up)
- [Verification](#verification)
- [Teardown](#teardown)
- [Sources](#sources)

## Model

A **harness** is what a person or another agent talks to in order to drive a
build. Two exist, they are **mutually exclusive**, and **at most one** is
deployed. No developer profile ships `vss-agent`, so a developer build carries
the sandbox or no harness at all; only `warehouse` (`bp_wh`) carries the
in-stack agent, and it never reaches Q3.

**Q3 is yes/no:** **yes** *(default)* deploys the host-side OpenShell sandbox;
**no** leaves host `vss` as the driver. A request naming **`vss-agent`** on a
developer Foundation is a Q3 **no** unless it also asks for a harness: say the
developer profiles no longer ship it and build without it (SKILL.md Q3). The sandbox is
the default Hermes image this repo builds; [`docs/openshell.mdx`](../../../docs/openshell.mdx)
owns gateway, policy, and bring-up. Headless builds get **no harness**.

**No developer profile ships `vss-agent`, and Q3 never adds it.** Everything
below about running without the agent applies to yes and no alike;
prerequisites, ingress, and bring-up apply only on yes.

## Connecting the Web UI to the sandbox

When a sandbox build includes `vss-ui`, connect its chat sidebar and Chat tab to
the harness API server through the embedded adapter, per
[`docs/openshell.mdx`](../../../docs/openshell.mdx#optional-connect-the-vss-web-ui-chat).
Do it **after** the sandbox exists: the bearer is `API_SERVER_KEY`, minted per
sandbox inside `/sandbox/.hermes/.env`, and a sandbox recreated later invalidates
both it and the forward.

Nothing moves on the browser's side — it still enters through the build's
ingress, and `vss-ui` stays on its Compose network. Only the UI's own outbound
hop is new, and it cannot be the gateway-managed URL: the gateway binds the
host's loopback, which a bridged container has no route to. The forward
publishes the sandbox's `8642` on Docker's default-bridge gateway address, which
is what `host.docker.internal` resolves to inside the container.

The adapter settings go in a `ui-hermes.override.yml` beside the build's
`resolved.yml`, and `vss-ui` is recreated against it — `resolved.yml` already
carries the resolver's values, so never regenerate it for this:

| Variable | Value |
|---|---|
| `AGENT_ADAPTER_ENABLED`, `NEXT_PUBLIC_AGENT_ADAPTER_ENABLED` | `true` |
| `AGENT_BACKEND_PROTOCOL` | `responses` — Hermes' API server implements the stateful Responses semantics the connector already sends |
| `AGENT_BACKEND_URL` | `http://host.docker.internal:8642` |
| `AGENT_BACKEND_MODEL` | `hermes-agent` |
| `AGENT_BACKEND_TOKEN` | the sandbox's `API_SERVER_KEY` |
| `NEXT_PUBLIC_FORCE_HTTP_CHAT_TRANSPORT`, `NEXT_PUBLIC_ENABLE_CHAT_SIDEBAR`, `NEXT_PUBLIC_ENABLE_CHAT_TAB` | `true` |
| `NEXT_PUBLIC_ENABLE_SEARCH_TAB` | `true`, on `search` only |

On `search`, the build's `resolved.yml` carries `NEXT_PUBLIC_ENABLE_SEARCH_TAB`
as `false` until a harness is wired, so the overlay must set it. Do not turn the
sidebar off there: the Search tab submits its queries through it.

Leave `AGENT_BACKEND_PATH` unset; `/v1/responses` is the `responses` default.

Once the overlay exists it is part of the build's deployment model: every later
command that creates or recreates a service passes
`-f resolved.yml -f ui-hermes.override.yml`, because `resolved.yml` alone brings
`vss-ui` back with the adapter off ([`deployment.md`](deployment.md#review-and-deploy)).

This connects the chat sidebar, the Chat tab and, on `search`, the Search tab.
It does not restore the ingress `/api`, `/chat`, `/websocket` routes, which
address the in-stack agent directly.

## The harness is never a service key

The harness is **not** a Compose service of the build and **must not** enter
`COMPOSE_PROFILES`, appear in `compose.yml`, or receive a file under
`patches/`. It has no image in the root Compose graph and resolution would fail
on the invented key. Treat it exactly as `<name>` is treated in the artifact
contract: a label outside the Compose model.

The OpenShell **gateway** is a Compose service of the `vss` project
([`deploy/docker/services/openshell/compose.yml`](../../../deploy/docker/services/openshell/compose.yml),
behind the `openshell` profile), started by the bring-up rather than by the
build's `COMPOSE_PROFILES`. It is one per host, and a teardown of the `vss`
project removes it and its `openshell-data` volume, so teardown stops while
another sandbox remains on it ([Shared gateway](teardown.md#shared-gateway--before-compose)).

Selecting the sandbox therefore never *adds* a key to the build. All it adds is
a host-side step after deployment (below).

## What removing the agent implies

Applies to **both** Q3 answers — a `yes` and a `no` alike.

**The developer profiles already ship without `vss-agent`, its `llm_*` peer, and
`phoenix`.** A harness-only build removes nothing; do not add them back. `lvs`
ships `llm_*` for `lvs-server`; add it elsewhere only when an enabled service
consumes it or a harness-local NIM needs it, named in `REQUESTED_PROFILES`
(`scripts/resolve_service_graph.py`). Keep `vss-ui` unless the request
is headless; its agent `depends_on` is optional and `normalize_resolved_yml.py`
drops dangling edges — never re-add a hard dependency in overrides.

### What the removal costs, and what it does not

Report what a build without the in-stack agent lacks: Web UI chat and, on
`search`, the Search tab (both answer through the sandbox adapter when wired,
and stop with no harness), the ingress `/api` routes, LVS summarization in the
UI with no harness, and `vss-generate-video-report-rag` (deprecated). Alerts, dashboards, VIOS ingest, and host
`vss` groups keep working — see `configure check` for what remains.

Source provisioning follows
[`provision-vios-source.md`](../../operations/vss-manage-video-io-storage/references/provision-vios-source.md)
on every deployment (`vss vios add`; no agent gate).

### Ingress is still required

The sandbox reaches the build only through `vss-haproxy-ingress`, as
`host.openshell.internal`. HAProxy 404s any `Host` header outside its
`known_host` allowlist ([`services/ingress.md`](services/ingress.md)), and the
shipped template admits `HOST_INTERNAL_ALIAS` — `host.openshell.internal` by
default — in both `known_host` and `h_main`, so the sandbox's origin needs no
override on any profile. Leave `EXTERNAL_IP` at its browser-facing value:
`alert-bridge` rewrites clip URLs to it, and pointing it at
`host.openshell.internal` leaves alert evidence unopenable. A curated
`patches/haproxy.cfg` keeps both `HOST_INTERNAL_ALIAS` entries of each ACL, or
the sandbox's origin 404s.

Q3 removes no key, so a named profile that reaches it stays a **stock deploy**
on either answer: the sandbox is added outside Compose, and the UI adapter
settings are environment values, not service keys. On yes, report both UI chat
and harness API entry points ([`brev.md`](brev.md) for origin links).

## Ordering

The harness needs the build's origin, and that origin does not exist until the
deployment answers. Run the steps in this order and no other:

| # | Step | Why here |
|---|---|---|
| 1 | Deploy `resolved.yml` | nothing to point a harness at yet |
| 2 | Readiness gate ([`readiness.md`](readiness.md)) | a harness pointed at a half-warm stack reports failures that are not its own |
| 3 | Resolve the origin | `http://$HOST_IP:$HAPROXY_HOST_PORT` from the deployed build |
| 4 | Bring up the harness | consumes that origin |

Skipping the readiness gate is the common failure: the sandbox comes up, the
first call from it fails, and the cause looks like the harness.

The CLI install, the gateway and the harness image depend on none of this and
can be done at any point; only `sandbox create` consumes the origin.

## Prerequisites

Beyond everything in [`prerequisites.md`](prerequisites.md) and
[`credentials.md`](credentials.md), the harness step needs the following.

**Check them at Q3, not at bring-up.** The sandbox is the default, so a build can
reach these requirements without anyone having asked for them. Any one missing is
a **blocker at harness selection**: name it, ask whether to supply it or
proceed with no harness, and deploy nothing until that is answered. Discovering it after the readiness gate means a deployed build
with no way to drive it.

- **`docker`, `curl`, `jq`, `tar` and `sha256sum` on `PATH`**, and outbound reach to
  GitHub releases. **Do not require the `openshell` CLI here**: a fresh host is
  a supported starting point, and Setup step 1 installs `openshell` and
  `openshell-prover` under `~/.local/share/openshell-$OPENSHELL_TAG/bin` at the
  gateway's release (isolated from `~/.local/bin` so it does not collide with
  NemoClaw).
- **An agent model provider**, and only the credential that provider needs. This
  is the harness's *own* LLM, unrelated to the build's `LLM_*` and `VLM_*` knobs.
  See [Harness model and provider](#harness-model-and-provider); the credential
  is **collected from the user** at Q3a, which is where a missing one surfaces.
- **`127.0.0.1:8080` free, or held by an OpenShell gateway.** The gateway is one
  per host, not per build or per sandbox, and re-running its Compose service
  leaves a live one alone — so a gateway already there is reused, not torn down.
  Anything else on that port is a blocker whose remedy is the user's.
- **`8642` free on Docker's default-bridge gateway address**, and only when the
  build wires the Web UI: that is what the forward publishes. A sandbox with no
  UI adapter needs no host port at all, because `--expose` routes through the
  gateway's own listener.
- **An ingress on `7777`.** The baked policy's `vss-backend` grant allowlists
  the literal pair `host.openshell.internal:7777` and interpolates nothing, so
  **a build that moves `HAPROXY_HOST_PORT` off `7777` has no matching entry**
  and every call from the sandbox returns `CONNECT tunnel failed, response 403`.
  Report that as a blocker naming the port; the policy is a checked-in asset
  proven against a boundary, not something to rewrite per build.

The LLM NIM's published port is in the same position: neither `30081` (`LLM_PORT`)
nor `30082` (a VLM NIM) is in any grant. A harness pointed at the build's own NIM
therefore needs the host-local provider profile, which declares the ports it may
reach — see the provider table below.

### Sandbox names on a shared host

At Q3, select a name in the `default` workspace. Use `hermes` only if it is free
or belongs to this build. If another build uses it, choose a free name such as
`hermes-b`. Do not replace another sandbox without explicit approval.
Deletion discards its sessions. Set `export SANDBOX_NAME=hermes-b` for that
choice before Setup step 1. Keep the name out of the shared `harness.env`.

## Harness model and provider

**Default to the remote OpenAI-compatible endpoint — Claude Opus 5 through the
NVIDIA Inference Hub**, which is what
[`openshell.env`](../../../deploy/docker/services/openshell/openshell.env) ships.
First ask the user which model the sandbox runs on, per [Harness model —
Q3a](../SKILL.md#harness-model--q3a). Another model on this same endpoint
replaces `HARNESS_MODEL` alone and keeps every other value below. Only a
request for a different *endpoint* changes the provider profile.

| Variable | Default | Note |
|---|---|---|
| `HARNESS_MODEL` | `aws/anthropic/bedrock-claude-opus-5` | Claude Opus 5 as the Inference Hub routes it. The id is **the endpoint's, not the model's**: `azure/anthropic/claude-opus-5` is the same model over another route, a provider's public API serves the bare `claude-opus-5`, and a model router takes a **route id**. Replace it whenever the endpoint changes |
| `HARNESS_BASE_URL` | `https://inference-api.nvidia.com/v1` | the NVIDIA Inference Hub gateway, reachable from NVIDIA infrastructure. Any OpenAI-compatible base URL replaces it: another gateway, a model router, a self-hosted server, or a provider's public API |
| `HARNESS_PROVIDER` | `agent-inference` | matches `openshell.env`; the profile below that authorizes `HARNESS_BASE_URL`'s host, and the name of the provider created from it |
| `HARNESS_API_KEY` | **no default** | the one credential name every provider profile declares; a real bearer token is required for a public endpoint. Take it from the environment or the platform secret store — never a literal in a command, a file, or skill output. Pass it **unquoted**: quotes are sealed into the credential |

**The profile is what authorizes the endpoint's host**, so an endpoint outside
the imported profile is unreachable however correct the URL is. One file each
covers the three choices, and only one is imported:

| Endpoint | `HARNESS_PROVIDER` (profile under `services/openshell/providers/`) | `HARNESS_API_KEY` |
|---|---|---|
| (a) OpenAI-compatible endpoint — the skill default | `agent-inference` | the endpoint's key |
| (b) a model served on this host, including the build's own LLM NIM | `agent-inference-local` | non-empty placeholder (e.g. `HARNESS_API_KEY=not-used`; no upstream secret needed) |
| (c) build.nvidia.com | `agent-inference-build` | an `nvapi-…` key, the `NVIDIA_API_KEY` value when the build has one |

Within a family the model id is free. Profile (b) declares `host.openshell.internal`
on `8000` (vLLM, NIM) and `11434` (Ollama) only, so a server on any other port —
the build's NIM on `30081` included — is unreachable until an entry is added to
a copy of that profile. Say so before taking the route rather than after the
first turn fails.

The agent never holds the key: the supervisor injects the real credential at
egress, which is why the image's `api_key` stays an `${env:HARNESS_API_KEY}`
placeholder and only its presence matters.

Keys for the default endpoint come from <https://inference.nvidia.com/key-management>.
Other rows in the provider table name their own sources. Read exported
`HARNESS_*` values and autonomous-mode env first ([`SKILL.md`](../SKILL.md#exception--autonomous-mode));
a missing required key is a blocker — never substitute another provider.

Profile (b) can reuse the build's LLM NIM when `LLM_MODE` is `local` or
`local_shared`: use `NIM_SERVED_MODEL_NAME` from `resolved.yml` as
`HARNESS_MODEL` (never `LLM_NAME_SLUG`), add the NIM port to a copy of the
local profile, and expect KV contention with build traffic. Profile (c) needs an
`nvapi-…` key from build.nvidia.com.

## Bring-up

Do not reimplement any of this.
[`docs/openshell.mdx`](../../../docs/openshell.mdx#setup) is the
single source of host-side harness logic — CLI install, gateway, image,
provider, sandbox, skill activation. From the checkout root, run Setup
through step 4, then
[verify and connect to a running VSS deployment](../../../docs/openshell.mdx#5-verify-and-connect-to-a-running-vss-deployment).
This section says only what a *build* changes about them.

**OpenShell v0.1.6 PATH and detached forward:** Setup step 1 installs
`openshell` into `$HOME/.local/share/openshell-$OPENSHELL_TAG/bin`, so every
fresh shell invocation that runs `openshell` must load the endpoint with
`set -a; . deploy/docker/services/openshell/openshell.env; set +a` and prepend
`export PATH="$HOME/.local/share/openshell-$OPENSHELL_TAG/bin:$PATH"` first.
Run `openshell forward start -d` without a pipe. The detached process keeps
stdout open. Redirect output to a file if necessary. Do not replace `-d`
with `setsid`. Then run **Verify the bridge forward** in the
[Web UI guide](../../../docs/openshell.mdx#optional-connect-the-vss-web-ui-chat).
This block resolves the bridge address again because `HG` is local to the setup subshell.

**OpenShell v0.1.6 idempotency:** `profile import` may report already-exists on
a shared host. If `provider create` reports already-exists, reuse it unchanged
when the key matches, create a build-scoped provider (`--name
"<build>-$HARNESS_PROVIDER" --type "$HARNESS_PROVIDER"` and pass that name to
`--provider`), or get explicit approval before `openshell provider update`.
For an approved replacement, delete only the selected sandbox.
Stop on a deletion error. Wait until the name disappears before you record it.

**Explicit NemoClaw evaluation requests:** only when the caller's prompt
explicitly asks to attach **NemoClaw** (for example, operational Harbor
evaluations whose prompt instructs you to onboard NemoClaw when
`$SKILLS_EVAL_OPERATIONAL_HARNESS=nemoclaw` and supplies
`$NEMOCLAW_SANDBOX_NAME`), onboard NemoClaw via
`deploy/docker/scripts/run_setup_notebook.py --notebook deploy/docker/scripts/deploy_nemoclaw.ipynb`
([`deploy/docker/scripts/nemoclaw/README.md`](../../../deploy/docker/scripts/nemoclaw/README.md))
instead of this OpenShell `hermes` sandbox. Ignore an ambient
`SKILLS_EVAL_OPERATIONAL_HARNESS` variable when the prompt asks for the default
harness or OpenShell (`run_leg.py` exports it on build evaluations too).

Export `SANDBOX_NAME` before Step 1. Put only the model, credential and origin
overrides in gitignored `harness.env` or export them after sourcing `openshell.env`.

| Value | For a build | Why |
|---|---|---|
| `VSS_PUBLIC_URL` | `http://host.openshell.internal:7777` — the `openshell.env` default, unchanged for a Compose build | the origin as **the sandbox** sees it, not `HOST_IP`. Set it only for a Kubernetes deployment, to that cluster's Ingress origin, which then also needs a policy entry |
| `HARNESS_BASE_URL`, `HARNESS_MODEL`, `HARNESS_PROVIDER` | the Q3a answers | the model values and the profile that authorizes them; a model change is a re-create, not a rebuild |
| `HARNESS_API_KEY` | from the environment or the secret store | the selected provider's credential, unquoted. Never into `openshell.env`, `override.env`, a transcript, or a summary |
| `SANDBOX_NAME` | The name selected at Q3, default `hermes` | Use the same name for creation, verification, forwarding, rotation and deletion. |

After Setup steps 1–3, confirm that `SANDBOX_NAME` matches the Q3 choice.
Before Step 4, record the name as a pending claim. The availability check does
not reserve the name. Run Step 4 in the same shell so `create_hermes` can
record the ID in `sandbox.id` after it verifies the unique claim label.
If either block fails, stop. Never adopt a sandbox by name.

```bash
SANDBOX_RECORD="$PWD/_builds/<name>/sandbox"
[[ ! -e ${SANDBOX_RECORD%/*}/nemoclaw-setup.log && ! -e $SANDBOX_RECORD.id && ! -e $SANDBOX_RECORD.deleting ]] &&
  bash skills/vss-build-vision-ai/scripts/openshell_sandbox.sh free "$SANDBOX_NAME" &&
  (set -C; printf '%s\n' "$SANDBOX_NAME" > "$SANDBOX_RECORD")
```

In each new shell, load the CLI settings above and restore this build's identity.
Run this before verification, forwarding, restart or rotation. Stop on failure.

```bash
SANDBOX_RECORD="$PWD/_builds/<name>/sandbox"
unset OPENSHELL_GATEWAY
export SANDBOX_NAME OPENSHELL_WORKSPACE=default
SANDBOX_NAME=$(cat "$SANDBOX_RECORD") &&
  SANDBOX_ID=$(cat "$SANDBOX_RECORD.id") &&
  bash skills/vss-build-vision-ai/scripts/openshell_sandbox.sh verify "$SANDBOX_NAME" "$SANDBOX_ID"
```

Capture the run: `… 2>&1 | tee "$REPO/_builds/<name>/harness-setup.log"`, with
`set -o pipefail` so the status is the command's and not `tee`'s, and `umask 077`
because the log echoes the settings. A non-zero exit is a blocker: report it with
the log path and stop, rather than going on to the UI link. If a failure leaves
only a pending claim, inspect the gateway with the owner. Do not delete a
sandbox without the ID from this build's successful create response.

### Harness source ref

Only when SKILL.md's [Harness source ref](../SKILL.md#harness-source-ref)
selected one. The build reads its context, so the ref is checked out into a
worktree and the build runs from there in place of Setup step 3 (then
continue at Setup step 4 with `$HARNESS_IMAGE`). A ref that does not
resolve is a blocker to report rather than a reason to fall back to the
checkout:

```bash
REPO="$(git rev-parse --show-toplevel)"
SRC="$REPO/_builds/<name>/harness-src"
unset HARNESS_IMAGE
git -C "$REPO" worktree remove --force "$SRC" 2>/dev/null || true
if [ ! -e "$SRC" ] \
  && git -C "$REPO" fetch -q origin "$REF" \
  && EXPECTED_SHA="$(git -C "$REPO" rev-parse --verify 'FETCH_HEAD^{commit}')" \
  && git -C "$REPO" worktree add -q --detach "$SRC" "$EXPECTED_SHA" \
  && [ "$(git -C "$SRC" rev-parse HEAD)" = "$EXPECTED_SHA" ]; then
  rc=0
  if ! grep -q '^COPY \.hermes/plugin ' "$SRC/.hermes/Dockerfile" 2>/dev/null; then
    echo "$REF predates the OpenShell harness image; no sandbox can be built from it" >&2
    rc=1
  elif VERSION="$(cd "$SRC/libs/vss/cli" && uvx --with hatch-vcs hatch version)"; then
    IMG="openshell-hermes-vss:${VERSION//+/-}-from-source"
    if docker build -f "$SRC/.hermes/Dockerfile" \
      ${HERMES_REF:+--build-arg HERMES_REF="$HERMES_REF"} \
      --build-arg VSS_PACKAGE_VERSION="$VERSION" \
      -t "$IMG" "$SRC"; then
      HARNESS_IMAGE="$IMG"
    else
      rc=$?
    fi
  else
    rc=$?
  fi
  git -C "$REPO" worktree remove --force "$SRC" || [ "$rc" -ne 0 ] || rc=$?
  (exit "$rc")
else
  echo "Failed to check out clean worktree for $REF at $SRC" >&2
  false
fi
```

Both the Dockerfile and the context come from the worktree, so the ref builds
its own image definition. A ref whose `.hermes/Dockerfile` does not build from
the repository root predates this image, and is a blocker to report, never a
build to retry another way. The version names the ref's own commit, so two refs
coexist as two images.
Quote the ref and the version `vss --version` reports inside the sandbox in the
summary.

The sandbox image ships only the **operation** skills — the ones whose `SKILL.md`
declares `vss-requires` — and `vss-hermes-sync` activates those the recorded
deployment can serve after `vss configure`. It does **not** receive this skill:
the sandbox operates the build it was given and is not expected to compose
further builds or manage the `_builds/` tree this run produced.

## Verification

The checks are in
[`docs/openshell.mdx`](../../../docs/openshell.mdx#5-verify-and-connect-to-a-running-vss-deployment) —
prover, sandbox state and effective policy, the exposed route, an end-to-end
agent turn, and the two that need a deployment: the CLI and its grant. Run
them, then confirm the two things a build adds:

1. **The build's own origin answers from inside the sandbox.** Setup step 5
   already runs `vss configure --base-url "$VSS_PUBLIC_URL"`; read
   what it prints. A partial deployment is normal, and the inactive skills name
   the service they wanted. A `403 CONNECT tunnel failed` is the egress policy
   (see [Prerequisites](#prerequisites)), not a deployment fault — the two have
   opposite fixes.
2. **The Web UI reaches the sandbox.** If the adapter is active, repeat the
   [bridge forward check](../../../docs/openshell.mdx#optional-connect-the-vss-web-ui-chat),
   including the Docker address lookup. Then send a real turn through the ingress
   (`POST /api/agent/runs`) and follow its `events_url` to `run.completed`.
   Both checks must pass. On `responses`, `/api/agent/connection` can return
   `{"state":"connected"}` even with a missing forward or incorrect `AGENT_BACKEND_TOKEN`.

### Name the sandbox in the summary

Report the sandbox name next to `http://default--${SANDBOX_NAME}.openshell.localhost:8080`.
Use that name for `openshell sandbox exec -n "$SANDBOX_NAME"`, `openshell policy get
"$SANDBOX_NAME"`, and the [Teardown](#teardown) delete. The sandbox lives outside the
Compose project, so nothing that lists the build reveals it, and a second build
under the same name replaces it. Say with it whether the bring-up **replaced** an
existing sandbox of that name, discarding its agent sessions; nothing else in the
run tells the user that happened.

The harness API server is authenticated with the per-sandbox `API_SERVER_KEY`,
so report its URL and hand over the recipe rather than the value:
`openshell sandbox exec -n "$SANDBOX_NAME" --no-tty -- sh -c '. /sandbox/.hermes/.env;
printf %s "$API_SERVER_KEY"'`. Never copy the key itself into the response or
into `override.env`.

## Teardown

The harness and the build are independent lifecycles: nothing in Compose
reaches the sandbox. Tearing down a build therefore starts with
[`teardown.md`](teardown.md#harness-sandbox--before-compose), which stops the
UI forward and deletes the sandbox.

Delete the sandbox **before** the Compose project when doing both, so the
harness is not left pointed at an origin that has stopped answering. Removing
the build's containers alone leaves a healthy sandbox with a dead origin, which
reports as a skill failure rather than a missing deployment.

The gateway, the image and the provider survive a sandbox delete by design, and
a later build reuses all three. A teardown of the `vss` project removes the
gateway and its `openshell-data` volume, provider included, once no other
sandbox remains on it, so the next bring-up starts both again.

## Sources

- [`docs/openshell.mdx`](../../../docs/openshell.mdx) and [`services/openshell/README.md`](../../../services/openshell/README.md) — the harness itself: architecture, setup steps, verification, and layout
- [`deploy/docker/services/openshell/`](../../../deploy/docker/services/openshell/), [`.hermes/`](../../../.hermes/), [`services/openshell/providers/`](../../../services/openshell/providers/)
- `deploy/docker/services/ui/compose.yml`
- `services/ui/DOCKER-README.md`
