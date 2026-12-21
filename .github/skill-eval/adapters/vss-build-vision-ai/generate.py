#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate Harbor tasks for the vss-build-vision-ai skill.

The skill translates a natural-language capability description into either a
stock developer-profile deployment or a delta overlay on exactly one current
developer profile. Build artifacts live under `_builds/<name>/` and always
contain `override.env`, `compose.yml`, and a directly deployable
`resolved.yml`. Optional service-definition patches live under `patches/`.

The specs exercise profile routing, canonical service selection, lean artifact
generation, Compose validation, and optional runtime deployment. The spec's
`profile` field is only the build-directory label recorded by the harness; it
is never a Compose profile.

## Platform topology

    "2xRTXPro" → g7e.12xlarge with 2× RTX PRO 6000 Blackwell
                  (gpu_type="RTX PRO 6000", gpu_count=2, min_vram=96 GB/GPU)
                  Pool member: vss-eval-rtx-2g

## Directory layout

    .github/skill-eval/datasets/vss-build-vision-ai/<spec_stem>/<platform_short>/
        task.toml
        instruction.md
        tests/test.sh
        tests/<spec>.json              (rendered — {{platform}}/{{repo_root}} substituted)
        tests/generic_judge.py
        solution/solve.sh
        skills/vss-build-vision-ai/   (full skill copy)
        skills/vss-deploy-dense-captioning/   (bundled for dense-captioning checks)
        skills/vss-deploy-detection-tracking-2d/ (bundled for RT-CV checks)
        skills/vss-deploy-video-embedding/   (bundled for RT-Embed checks)
        skills/vss-summarize-video/      (bundled for LVS summarize API checks)
        environment/Dockerfile           (FROM scratch; BrevEnvironment takes over)

Usage from the repository root:
    python3 .github/skill-eval/adapters/vss-build-vision-ai/generate.py \\
        --output-dir .github/skill-eval/datasets/vss-build-vision-ai \\
        --skill-dir skills/vss-build-vision-ai \\
        --vios-skill-dir skills/operations/vss-manage-video-io-storage \\
        --rtvi-skill-dir skills/deployment/vss-deploy-dense-captioning \\
        --rtcv-skill-dir skills/deployment/vss-deploy-detection-tracking-2d \\
        --rtembed-skill-dir skills/deployment/vss-deploy-video-embedding \\
        --summarize-skill-dir skills/operations/vss-summarize-video \\
        --spec skills/vss-build-vision-ai/evals/vdr_1_quickstart_vision_agent.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# Platform table — maps spec platform keys to brev_env task.toml metadata.
# The "2xRTXPro" key is specific to this skill (requires 2 GPUs for the
# full IN-1 stack: RT-VLM in-process + SDRC + VIOS).
# ---------------------------------------------------------------------------

PLATFORMS: dict[str, dict] = {
    # CPU/plan-only specs with runtime_deploy=false declare ANY with gpu_count=0
    "ANY": {
        "short_name":       "any",
        "gpu_type":         "",       # skipped when gpu_count == 0
        "gpu_count":        0,
        "min_vram_per_gpu": 0,
        "brev_search":      "",       # skipped when gpu_count == 0
        "min_root_disk_gb": 220,
    },
    # Primary target for vss-build-vision-ai IN-1
    # Key matches the spec's resources.platforms declaration ("RTXPRO6000BW")
    # and the platform naming convention shared by the VSS eval adapters.
    "RTXPRO6000BW": {
        "short_name":       "rtxpro6000bw",
        "gpu_type":         "RTX PRO 6000",
        "gpu_count":        1,
        "min_vram_per_gpu": 96,
        "brev_search":      "RTX PRO",
        "min_root_disk_gb": 220,
    },
    # Secondary — keep common names usable from CLI if needed
    "H100": {
        "short_name":       "h100",
        "gpu_type":         "H100",
        "gpu_count":        2,
        "min_vram_per_gpu": 80,
        "brev_search":      "H100",
        "min_root_disk_gb": 220,
    },
    "L40S": {
        "short_name":       "l40s",
        "gpu_type":         "L40S",
        "gpu_count":        2,
        "min_vram_per_gpu": 48,
        "brev_search":      "L40S",
        "min_root_disk_gb": 220,
    },
}

DEFAULT_PLATFORM = "RTXPRO6000BW"


def _allows_any_platform(spec: dict) -> bool:
    """Zero-GPU ANY tasks are only valid for non-deploying specs that declare ANY."""
    spec_platforms = (spec.get("resources") or {}).get("platforms") or {}
    return "ANY" in spec_platforms and not bool(spec.get("runtime_deploy", True))

# Prepended to every instruction.md because the eval runner cannot answer
# interactive deployment confirmations.
PREAMBLE = (
    "You are running inside a non-interactive evaluation harness. "
    "You are pre-authorized to deploy prerequisites autonomously — "
    "do not pause to ask for confirmation on `/vss-build-vision-ai` or any other "
    "setup action the trial requires. This wording is what activates the skill's "
    "autonomous-mode exception (SKILL.md, 'Exception — autonomous mode'), which "
    "skips the Q1/Q2 intake, Q3 harness selection, and Step 6 diagram approval; "
    "without it a trial hangs on a confirmation no human is present to give."
)

GENERIC_JUDGE = Path(__file__).resolve().parents[2] / "verifiers" / "generic_judge.py"


# ---------------------------------------------------------------------------
# Template substitution
# ---------------------------------------------------------------------------

def _substitute_spec(spec: dict, platform: str) -> dict:
    """Replace {{platform}} and {{repo_root}} placeholders in every string
    field of the spec. Returns a fully-resolved copy suitable for tests/."""
    substitutions = {
        "platform": platform,
        "repo_root": "$HOME/video-search-and-summarization",
    }
    pattern = re.compile(r"\{\{\s*(\w+)\s*\}\}")

    _LEGACY_REPO = "/home/ubuntu/video-search-and-summarization"
    _PORTABLE_REPO = "$HOME/video-search-and-summarization"

    def _sub(value):
        if isinstance(value, str):
            rendered = pattern.sub(
                lambda m: str(substitutions.get(m.group(1), m.group(0))),
                value,
            )
            return rendered.replace(_LEGACY_REPO, _PORTABLE_REPO)
        if isinstance(value, list):
            return [_sub(v) for v in value]
        if isinstance(value, dict):
            return {k: _sub(v) for k, v in value.items()}
        return value

    return _sub(spec)


# ---------------------------------------------------------------------------
# Per-file generators
# ---------------------------------------------------------------------------

def generate_test_script(step: int, spec_name: str) -> str:
    """Shell wrapper invoking the generic LLM-as-judge verifier for one step.
    Harbor reads /logs/verifier/reward.txt."""
    return (
        "#!/bin/bash\n"
        f"# vss-build-vision-ai verifier (step {step}): delegates to generic_judge.\n"
        "set -uo pipefail\n"
        "\n"
        'TEST_DIR="$(cd "$(dirname "$0")" && pwd)"\n'
        "\n"
        'python3 "$TEST_DIR/generic_judge.py" \\\n'
        f'    --spec "$TEST_DIR/{spec_name}" --step {step}\n'
    )


def generate_solve_script(
    platform: str,
    build_profile: str,
    artifact_expected: bool,
) -> str:
    """Gold solution stub — verifier drives assertions independently;
    solve.sh confirms the resolved artifact contract for build turns."""
    lines = [
        "#!/bin/bash\n"
        f"# Gold solution: vss-build-vision-ai / {build_profile} on {platform}\n"
        "set -euo pipefail\n"
        "\n"
        'REPO_ROOT="${HOME}/video-search-and-summarization"\n'
        f'BUILD_DIR="${{REPO_ROOT}}/_builds/{build_profile}"\n'
        "\n"
    ]
    if artifact_expected:
        lines.extend(
            [
                "for artifact in override.env compose.yml resolved.yml; do\n",
                '    if [ ! -f "${BUILD_DIR}/${artifact}" ]; then\n',
                '        echo "Build output missing: ${BUILD_DIR}/${artifact}"\n',
                "        exit 1\n",
                "    fi\n",
                "done\n",
                'grep -q "^FOUNDATION=" "${BUILD_DIR}/override.env"\n',
                'grep -q "^COMPOSE_PROFILES=" "${BUILD_DIR}/override.env"\n',
                'docker compose -f "${BUILD_DIR}/resolved.yml" config --quiet\n',
                'uv run "${REPO_ROOT}/skills/vss-build-vision-ai/scripts/validate_resolved_yml.py" '
                '"${BUILD_DIR}/resolved.yml" --repo-root "${REPO_ROOT}"\n',
                'echo "Resolved build output found at ${BUILD_DIR}; verifier will drive the assertions."\n',
            ]
        )
    else:
        lines.append(
            'echo "No artifact required for this proposal-only turn; verifier will drive the assertions."\n'
        )
    return "".join(lines)


# ---------------------------------------------------------------------------
# Task generation
# ---------------------------------------------------------------------------

def generate_task(
    platform: str,
    spec: dict,
    output_root: Path,
    skill_dir: Path,
    vios_skill_dir: Path | None,
    rtvi_skill_dir: Path | None,
    rtcv_skill_dir: Path | None,
    rtembed_skill_dir: Path | None,
    summarize_skill_dir: Path | None,
    report_skill_dir: Path | None = None,
) -> None:
    """Emit one Harbor task directory per entry in spec['expects'].
    Multi-step specs produce step-N/ subdirs; single-step specs are flat."""
    if platform == "ANY" and not _allows_any_platform(spec):
        raise ValueError(
            "platform 'ANY' requires runtime_deploy=false and an explicit "
            "resources.platforms.ANY declaration in the eval spec"
        )
    pspec = dict(PLATFORMS[platform])  # copy so we can override per-spec
    # Let the spec's resources.platforms[platform].gpu_count override the
    # adapter default — the spec is authoritative for fleet sizing.
    spec_platform_res = (spec.get("resources") or {}).get("platforms", {}).get(platform, {})
    if "gpu_count" in spec_platform_res:
        pspec["gpu_count"] = int(spec_platform_res["gpu_count"])
    platform_short = pspec["short_name"]
    expects = spec.get("expects") or []
    spec_name = Path(spec.get("_source_path", "spec.json")).name or "spec.json"
    # Build profile slug from spec (e.g. "in-1")
    build_profile: str = spec.get("profile", "")
    if not build_profile:
        build_profile = Path(spec_name).stem  # fallback to spec filename stem

    rendered_spec = _substitute_spec(spec, platform)
    runtime_deploy = bool(spec.get("runtime_deploy", True))
    judge_max_turns = int(spec.get("judge_max_turns", 60))

    # dataset group = spec stem (e.g. "vdr_1_quickstart_vision_agent")
    dataset_group = Path(spec_name).stem

    for idx, expect in enumerate(rendered_spec.get("expects") or [], 1):
        step_dir = output_root / dataset_group / platform_short
        if len(expects) > 1:
            step_dir = step_dir / f"step-{idx}"
        step_dir.mkdir(parents=True, exist_ok=True)

        # ---- instruction.md ------------------------------------------------
        # Note: spec.env notes and query are rendered ({{...}} substituted).
        lines = [
            PREAMBLE,
            "",
            f"Use the `/vss-build-vision-ai` skill for the "
            f"`{build_profile}` profile on `{platform}`. "
            "Work from `$HOME/video-search-and-summarization` (the VSS repository root).",
            "",
            f"## Query {idx} of {len(expects)}",
            "",
            expect.get("query", ""),
            "",
            "## Environment notes",
            "",
            rendered_spec.get("env", ""),
            "",
            "Run autonomously without prompting for confirmation.",
            "",
        ]
        (step_dir / "instruction.md").write_text("\n".join(lines) + "\n")

        # ---- task.toml -----------------------------------------------------
        step_suffix = f"-step-{idx}" if len(expects) > 1 else ""
        task_description = (
            f"Build+deploy {build_profile} profile"
            if runtime_deploy
            else f"Build {build_profile} profile"
        )
        meta_lines = [
            "[task]",
            f'name = "nvidia-vss/vss-build-vision-ai-{dataset_group}-{platform_short}{step_suffix}"',
            f'description = "{task_description} ({idx}/{len(expects)}) on {platform}"',
            f'keywords = ["vss-build-vision-ai", "build", "{build_profile}", "{platform}"]',
            "",
            "[agent]",
            "timeout_sec = 600.0",
            "",
            "[environment]",
            'skills_dir = "/skills"',
            "",
            "[verifier.env]",
            'ANTHROPIC_API_KEY = "${ANTHROPIC_API_KEY}"',
            'ANTHROPIC_BASE_URL = "${ANTHROPIC_BASE_URL}"',
            'ANTHROPIC_MODEL = "${ANTHROPIC_MODEL}"',
            # JUDGE_MAX_TURNS bumped from default 25 because the IN-1 spec carries
            # 20 checks — many requiring live service probes (ES, Kafka, VIOS,
            # RT-VLM) and trajectory-derived IDs; standard 25 turns is tight.
            f'JUDGE_MAX_TURNS = "{judge_max_turns}"',
            "",
            "[metadata]",
            'skill = "vss-build-vision-ai"',
            # `profile` is a build-directory label used only for task provenance.
            f'profile = "{build_profile}"',
            f'platform = "{platform}"',
            f'gpu_count = {pspec["gpu_count"]}',
        ]
        # Only emit GPU selectors when a real GPU is required; for gpu_count==0
        # (ANY platform), brev_env.py skips the GPU-type check.
        if pspec["gpu_count"] > 0 and pspec["gpu_type"]:
            meta_lines.extend(
                [
                    f'gpu_type = "{pspec["gpu_type"]}"',
                    f'brev_search = "{pspec["brev_search"]}"',
                    f'min_vram_gb_per_gpu = {pspec["min_vram_per_gpu"]}',
                ]
            )
        meta_lines.extend(
            [
                f'min_root_disk_gb = {pspec["min_root_disk_gb"]}',
                # No requires_deployed_vss — the skill builds itself and deploys only
                # when the spec's runtime checks require it.
                "requires_deployed_vss = false",
                f"runtime_deploy = {str(runtime_deploy).lower()}",
                # No prerequisite_deploy_mode — not an alerts stack trial.
                f"step_index = {idx}",
                f"step_count = {len(expects)}",
                f"check_count = {len(expect.get('checks') or [])}",
                "",
            ]
        )
        (step_dir / "task.toml").write_text("\n".join(meta_lines))

        # ---- environment/ --------------------------------------------------
        env_dir = step_dir / "environment"
        env_dir.mkdir(exist_ok=True)
        (env_dir / "Dockerfile").write_text("FROM scratch\n")

        # ---- tests/ --------------------------------------------------------
        tests_dir = step_dir / "tests"
        tests_dir.mkdir(exist_ok=True)
        (tests_dir / "test.sh").write_text(generate_test_script(idx, spec_name))
        if GENERIC_JUDGE.exists():
            shutil.copy(GENERIC_JUDGE, tests_dir / "generic_judge.py")
        # Ship the rendered spec so the verifier's judge sees substituted paths
        (tests_dir / spec_name).write_text(json.dumps(rendered_spec, indent=2))

        # ---- solution/ -----------------------------------------------------
        solution_dir = step_dir / "solution"
        solution_dir.mkdir(exist_ok=True)
        artifact_expected = expect.get("artifact_expected", True)
        if not isinstance(artifact_expected, bool):
            raise ValueError(
                f"expects[{idx}].artifact_expected must be a JSON boolean"
            )
        (solution_dir / "solve.sh").write_text(
            generate_solve_script(platform, build_profile, artifact_expected)
        )

        # Bundle the build skill itself plus the service skills the spec may
        # need after generation.
        profile = str(spec.get("profile", "")).lower()
        spec_text = json.dumps(spec, sort_keys=True).lower()
        skills_to_copy: list[tuple[Path | None, str]] = [
            (skill_dir, "vss-build-vision-ai"),
            (vios_skill_dir, "vss-manage-video-io-storage"),
        ]
        wants_dense_captioning = profile == "in-1" or any(
            token in spec_text
            for token in ("dense-caption", "captioning", "rt-vlm", "vlm-captions")
        )
        wants_rt_cv = any(
            token in spec_text
            for token in (
                "rt-cv",
                "rtdetr",
                "rt-detr",
                "bounding box",
                "object detection",
                "detection/tracking",
                "tracking metadata",
            )
        )
        wants_rt_embed = any(
            token in spec_text
            for token in (
                "rt-embed",
                "rtvi-embed",
                "video-embedding",
                "video embedding",
                "frame embedding",
                "mdx-embed",
                "in-3",
            )
        )
        wants_summarization = any(
            token in spec_text
            for token in (
                "summarization",
                "summarize",
                "lvs",
                "long video summary",
                "video summary",
                "v1/summarize",
            )
        )
        wants_report = any(
            token in spec_text
            for token in (
                "vss-generate-video-report",
                "generate-video-report",
                "video report",
                "sop compliance report",
                "mode c",
            )
        )
        if wants_dense_captioning:
            skills_to_copy.append((rtvi_skill_dir, "vss-deploy-dense-captioning"))
        if wants_rt_cv:
            skills_to_copy.append((rtcv_skill_dir, "vss-deploy-detection-tracking-2d"))
        if wants_rt_embed:
            skills_to_copy.append((rtembed_skill_dir, "vss-deploy-video-embedding"))
        if wants_summarization:
            skills_to_copy.append((summarize_skill_dir, "vss-summarize-video"))
        if wants_report:
            skills_to_copy.append((report_skill_dir, "vss-generate-video-report"))
        skills_root = step_dir / "skills"
        if skills_root.exists():
            shutil.rmtree(skills_root)
        skills_root.mkdir(exist_ok=True)
        for src, name in skills_to_copy:
            if src and src.exists():
                dst = skills_root / name
                shutil.copytree(src, dst)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--output-dir", required=True,
        help="Dataset output root (e.g. .github/skill-eval/datasets/vss-build-vision-ai)",
    )
    parser.add_argument(
        "--skill-dir", required=True,
        help="Path to skills/vss-build-vision-ai",
    )
    parser.add_argument(
        "--vios-skill-dir", default=None,
        help="Path to skills/operations/vss-manage-video-io-storage (bundled for post-deploy VIOS checks)",
    )
    parser.add_argument(
        "--rtvi-skill-dir", default=None,
        help="Path to skills/deployment/vss-deploy-dense-captioning (bundled for RT-VLM checks)",
    )
    parser.add_argument(
        "--rtcv-skill-dir", default=None,
        help="Path to skills/deployment/vss-deploy-detection-tracking-2d (bundled for RT-CV checks)",
    )
    parser.add_argument(
        "--rtembed-skill-dir", default=None,
        help="Path to skills/deployment/vss-deploy-video-embedding (bundled for RT-Embed checks)",
    )
    parser.add_argument(
        "--summarize-skill-dir", default=None,
        help="Path to skills/operations/vss-summarize-video (bundled for LVS summarize API checks)",
    )
    parser.add_argument(
        "--report-skill-dir", default=None,
        help="Path to skills/operations/vss-generate-video-report (bundled for SOP report checks)",
    )
    parser.add_argument(
        "--spec", default=None,
        help="Path to the eval spec JSON (default: <skill-dir>/evals/vdr_1_quickstart_vision_agent.json)",
    )
    parser.add_argument(
        "--platform", default=None,
        choices=list(PLATFORMS.keys()),
        help=f"Generate for this platform only (default: {DEFAULT_PLATFORM})",
    )
    parser.add_argument(
        "--all-platforms", action="store_true",
        help="Fan out across every eligible GPU platform (plus ANY when declared by a non-deploying spec)",
    )
    args = parser.parse_args()

    output_root = Path(args.output_dir)
    skill_dir = Path(args.skill_dir)
    vios_skill_dir = Path(args.vios_skill_dir) if args.vios_skill_dir else None
    rtvi_skill_dir = Path(args.rtvi_skill_dir) if args.rtvi_skill_dir else None
    rtcv_skill_dir = Path(args.rtcv_skill_dir) if args.rtcv_skill_dir else None
    rtembed_skill_dir = Path(args.rtembed_skill_dir) if args.rtembed_skill_dir else None
    summarize_skill_dir = Path(args.summarize_skill_dir) if args.summarize_skill_dir else None
    report_skill_dir = Path(args.report_skill_dir) if args.report_skill_dir else None
    repo_root = skill_dir.resolve().parents[1]

    def _find_skill(name: str, subdirs: tuple[str, ...] = ("", "operations", "deployment")) -> Path | None:
        """Locate a skill directory under skills/ or skills/<subdir>/."""
        for sub in subdirs:
            candidate = repo_root / "skills" / sub / name if sub else repo_root / "skills" / name
            if candidate.exists():
                return candidate
        return None

    if vios_skill_dir is None:
        vios_skill_dir = _find_skill("vss-manage-video-io-storage")
    if rtvi_skill_dir is None:
        rtvi_skill_dir = _find_skill("vss-deploy-dense-captioning")
    if rtcv_skill_dir is None:
        rtcv_skill_dir = _find_skill("vss-deploy-detection-tracking-2d")
    if rtembed_skill_dir is None:
        rtembed_skill_dir = _find_skill("vss-deploy-video-embedding")
    if summarize_skill_dir is None:
        summarize_skill_dir = _find_skill("vss-summarize-video")
    if report_skill_dir is None:
        report_skill_dir = _find_skill("vss-generate-video-report")

    spec_path = (
        Path(args.spec)
        if args.spec
        else (skill_dir / "evals" / "vdr_1_quickstart_vision_agent.json")
    )
    if not spec_path.exists():
        print(f"spec not found: {spec_path}", file=sys.stderr)
        sys.exit(1)

    spec = json.loads(spec_path.read_text())
    spec["_source_path"] = str(spec_path)

    # Determine platforms from spec.resources.platforms filtered by CLI
    spec_platforms = list((spec.get("resources") or {}).get("platforms") or {})
    allows_any = _allows_any_platform(spec)
    if args.platform:
        if args.platform == "ANY" and not allows_any:
            parser.error(
                f"--platform ANY is only valid for non-deploying specs that declare "
                f"resources.platforms.ANY ({spec_path.name} does not)"
            )
        platforms = [args.platform]
    elif args.all_platforms:
        platforms = [p for p in PLATFORMS if p != "ANY" or allows_any]
    elif spec_platforms:
        # Use the spec's declared platforms, filtered to known entries
        if "ANY" in spec_platforms and not allows_any:
            parser.error(
                f"{spec_path.name} declares ANY but requires runtime_deploy=false "
                f"for zero-GPU tasks"
            )
        platforms = [p for p in spec_platforms if p in PLATFORMS]
        if not platforms:
            print(
                f"WARNING: spec platforms {spec_platforms} not in PLATFORMS table — "
                f"using default {DEFAULT_PLATFORM}",
                file=sys.stderr,
            )
            platforms = [DEFAULT_PLATFORM]
    else:
        platforms = [DEFAULT_PLATFORM]

    print("=== Inputs ===")
    print(f"  output_dir   : {output_root}")
    print(f"  skill_dir    : {skill_dir}")
    print(f"  spec         : {spec_path}")
    print(f"  platforms    : {platforms}")
    print(f"  queries      : {len(spec.get('expects', []))}")
    print(f"  total checks : {sum(len(q.get('checks', [])) for q in spec.get('expects', []))}")
    print()

    dataset_group = Path(spec_path.name).stem
    for platform in platforms:
        task_id = PLATFORMS[platform]["short_name"]
        print(f"  GEN  vss-build-vision-ai/{dataset_group}/{task_id}")
        generate_task(
            platform, spec, output_root, skill_dir,
            vios_skill_dir, rtvi_skill_dir, rtcv_skill_dir, rtembed_skill_dir,
            summarize_skill_dir, report_skill_dir,
        )

    print()
    print(f"Generated {len(platforms)} task(s) under {output_root}/{dataset_group}/")


if __name__ == "__main__":
    main()
