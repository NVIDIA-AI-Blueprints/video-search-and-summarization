#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Exercise the Dockerfile's pip build constraint using an offline PEP 517 build.

A tiny wheelhouse models the removed CMaker API: scikit-build 0.18.1 has it,
1.0.0 does not. No OpenCV compilation, registry access, or downloads are needed.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

DOCKERFILE = (
    Path(__file__).resolve().parents[2]
    / "services/analytics/behavior-analytics/docker/Dockerfile"
)


def write_wheel(
    directory: Path, name: str, version: str, files: dict[str, str]
) -> Path:
    dist_info = f"{name}-{version}.dist-info"
    path = directory / f"{name}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as wheel:
        for filename, content in files.items():
            wheel.writestr(filename, content)
        wheel.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        wheel.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr(f"{dist_info}/RECORD", "")
    return path


class OpenCVBuildConstraintTest(unittest.TestCase):
    def test_isolated_build_keeps_the_cmaker_api(self):
        dockerfile = DOCKERFILE.read_text()
        constraint = re.search(r"'(scikit-build==[^']+)'", dockerfile)
        self.assertIsNotNone(constraint, "the OpenCV build must pin scikit-build")
        self.assertIn(
            "PIP_BUILD_CONSTRAINT=/tmp/opencv-build-constraints.txt \\\n    $PYBIN/pip wheel",
            dockerfile,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheelhouse = root / "wheelhouse"
            wheelhouse.mkdir()
            for version, cmaker in (
                ("0.18.1", "class CMaker:\n    pass\n"),
                ("1.0.0", "# CMaker was removed in scikit-build 1.0\n"),
            ):
                write_wheel(
                    wheelhouse,
                    "scikit_build",
                    version,
                    {"skbuild/__init__.py": "", "skbuild/cmaker.py": cmaker},
                )
            # Build-wheel implementation is deliberately stdlib-only, allowing
            # pip to exercise a real isolated build without external packages.
            write_wheel(
                wheelhouse,
                "probe",
                "0.0.0",
                {"probe.py": ""},
            )
            project = root / "project"
            project.mkdir()
            (project / "pyproject.toml").write_text(
                '[build-system]\nrequires = ["scikit-build>=0.14.0"]\n'
                'build-backend = "backend"\nbackend-path = ["."]\n'
            )
            (project / "backend.py").write_text(
                "import shutil\nfrom pathlib import Path\n"
                "from skbuild import cmaker\n"
                "def get_requires_for_build_wheel(config_settings=None):\n"
                "    cmaker.CMaker\n    return []\n"
                "def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):\n"
                f"    source = Path({str(wheelhouse / 'probe-0.0.0-py3-none-any.whl')!r})\n"
                "    shutil.copyfile(source, Path(wheel_directory) / source.name)\n"
                "    return source.name\n"
            )
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("PIP_")
            }
            env.update(
                PIP_NO_INDEX="1",
                PIP_FIND_LINKS=str(wheelhouse),
                PIP_CONFIG_FILE=os.devnull,
                PIP_DISABLE_PIP_VERSION_CHECK="1",
            )
            command = [
                sys.executable,
                "-m",
                "pip",
                "wheel",
                str(project),
                "--no-deps",
                "--no-cache-dir",
                "--wheel-dir",
                str(root / "output"),
            ]
            broken = subprocess.run(
                command,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn("has no attribute 'CMaker'", broken.stdout + broken.stderr)

            constraints = root / "constraints.txt"
            constraints.write_text(constraint.group(1) + "\n")
            env["PIP_BUILD_CONSTRAINT"] = str(constraints)
            fixed = subprocess.run(
                command,
                env=env,
                text=True,
                capture_output=True,
                timeout=60,
                check=False,
            )
            self.assertEqual(fixed.returncode, 0, fixed.stdout + fixed.stderr)
            self.assertTrue((root / "output/probe-0.0.0-py3-none-any.whl").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
