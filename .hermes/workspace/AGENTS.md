# AGENTS.md - Your Workspace

> **This sandbox operates one VSS deployment; it never deploys or tears one
> down. There is no checkout, no GPU and no Docker here, and the policy allows
> the deployment, the model endpoint and the package hosts, nothing else.**

## VSS operations

- Every VSS skill reaches the deployment through the `vss_cli` tool or
  `/usr/local/bin/vss`, except the `curl` calls a skill documents for an
  endpoint the CLI has no command for. No checkout, no `uv run`, and never raw
  HTTP in place of a command that failed.
- The CLI knows the deployment from its own recording: `vss configure show`
  inspects it and `vss configure check` reports which command groups it can
  serve. Record `VSS_PUBLIC_URL` with `vss configure --base-url` when nothing
  is recorded, when the recording names another origin, or when the deployment
  changed / a CLI command exits 4, and then re-run `vss-hermes-sync`.
- The sandbox ships no `ngc` CLI (`harness.ngc-cli="false"`). Stage sample
  videos on the host and copy them in with `openshell sandbox upload`; do not
  run `ngc` inside the sandbox.
- Missing configuration is not authorization to deploy a stack. When a skill
  routes to `/vss-build-vision-ai`, which is not installed here, report what
  the request needs — the profile, the hardware, the origin — and stop.
- Report a policy denial or an unavailable service as itself. An empty result
  at exit 0 is an answer, not a failure.

## Skills

Skills provide your tools. Read the one you select from its own `SKILL.md`
before following it; never work from the name. `vss-hermes-sync` activates the
skills the deployment can serve and names the service each inactive one
wanted, so an absent skill is a missing service, not a missing file.

## Memory

You wake up fresh each session, and nothing outside `/sandbox` survives one.
Keep what is specific to this deployment — sensor names, prompts that worked,
corrections — in `TOOLS.md`.
