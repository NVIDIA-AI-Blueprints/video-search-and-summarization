# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Exercise setup model selection without starting containers or benchmarks."""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml


PERF_ROOT = Path(__file__).resolve().parents[1]
SETUP = (PERF_ROOT / "scripts/native_setup_perf_env.sh").read_text()
SELECTION = SETUP[
    SETUP.index("apply_model_preset() {"):
    SETUP.index('if [[ "${VLLM_ENABLE_PREFIX_CACHING,,}')
]


class ModelSelectionTest(unittest.TestCase):
    def select(self, config, **overrides):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.yaml"
            path.write_text(config)
            env = {"PATH": os.environ["PATH"], "VENV_DIR": sys.prefix,
                   "BENCHMARK_CONFIG": str(path)}
            env.update({key: "" for key in ("_CALLER_VLM_MODEL_PRESET_SET",
                        "_CALLER_MODEL_PATH_SET", "_CALLER_VLM_MODEL_TO_USE_SET")})
            env.update(overrides)
            return subprocess.run(
                ["bash", "-c", 'set -euo pipefail; '
                 'die() { echo "$*" >&2; exit 1; }; '
                 'VLM_MODEL_PRESET=${VLM_MODEL_PRESET:-}; '
                 'MODEL_PATH=${MODEL_PATH:-}; VLM_MODEL_TO_USE=${VLM_MODEL_TO_USE:-};\n'
                 + SELECTION + '\nprintf "%s\\n%s\\n" "$VLM_MODEL_TO_USE" "$MODEL_PATH"'],
                env=env, capture_output=True, text=True, timeout=10,
            )

    def test_yaml_styles_resolve_the_same_model(self):
        for value in ('cr3-nano-reasoner-nvfp4', '"cr3-nano-reasoner-nvfp4"',
                      "'cr3-nano-reasoner-nvfp4'", 'cr3-nano-reasoner-nvfp4 # Thor'):
            with self.subTest(value=value):
                result = self.select(f"global:\n  model_preset: {value}\n")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    "cosmos-reason3",
                    "ngc:nim/nvidia/cosmos3-nano-reasoner:modelopt-nvfp4-full-quantize-final_format_fix",
                ])

    def test_invalid_model_configuration_cannot_fall_back(self):
        for config in ("global: [", "[]", "global: []", "global: {}",
                       "global:\n  model_preset:", "global:\n  model_preset: false",
                       "global:\n  model_preset: []", "global:\n  model_preset: ''",
                       "global:\n  model_preset: ' cr3-nano-reasoner-nvfp4 '",
                       "global:\n  model_preset: unknown-model"):
            with self.subTest(config=config):
                result = self.select(config)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_conflicting_environment_is_rejected(self):
        config = 'global:\n  model_preset: cr3-nano-reasoner-nvfp4\n'
        for overrides in (
            {"_CALLER_VLM_MODEL_PRESET_SET": "x", "VLM_MODEL_PRESET": "cr2-fp8-static-kv8"},
            {"_CALLER_MODEL_PATH_SET": "x", "MODEL_PATH": "stale-cr2-path"},
            {"_CALLER_VLM_MODEL_TO_USE_SET": "x", "VLM_MODEL_TO_USE": "cosmos-reason2"},
        ):
            with self.subTest(overrides=overrides):
                result = self.select(config, **overrides)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, "")

    def test_legacy_profile_requires_explicit_model(self):
        result = self.select("global: {}", VLM_MODEL_PRESET="cr2-fp8-static-kv8")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("cosmos-reason2-8b:0303-fp8-static-kv8", result.stdout)

    def test_every_enabled_hardware_uses_its_generated_profile_model(self):
        matrix = yaml.safe_load((PERF_ROOT / "configs/perf-configs.yaml").read_text())
        for row in matrix["perf_configs"]:
            if not row.get("enabled"):
                continue
            with self.subTest(hardware=row["nodeLabel"]):
                profile = PERF_ROOT / row.get("benchmarkConfig", "configs/config.yaml")
                config = yaml.safe_load(profile.read_text())
                self.assertEqual(config["global"]["model_preset"], row["vlmModel"])
                result = self.select(yaml.safe_dump(config, sort_keys=False))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f'preset={row["vlmModel"]} ', result.stderr)
                self.assertNotIn("cosmos-reason2-8b", result.stdout)


if __name__ == "__main__":
    unittest.main()
