#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fail unless the built ``nvidia-vss-core`` / ``nvidia-vss-cli`` wheels can go to PyPI.

Usage: ``check_release_wheels.py <dist-dir>``

Checks, per the PyPI and Kitmaker Portal requirements:

* exactly one wheel for each distribution, both at the same version;
* the version is PEP 440 public (no ``+local`` segment, which PyPI rejects), so
  the wheels must be built from a clean ``v*`` tag;
* the CLI pins ``nvidia-vss-core`` to exactly that version;
* each wheel carries its LICENSE and a README long description.
"""

from __future__ import annotations

import email
from pathlib import Path
import sys
import zipfile

DISTS = ("nvidia_vss_core", "nvidia_vss_cli")


def _metadata(wheel: Path) -> email.message.Message:
    with zipfile.ZipFile(wheel) as zf:
        names = zf.namelist()
        meta = next(n for n in names if n.endswith(".dist-info/METADATA"))
        message = email.message_from_bytes(zf.read(meta))
        message["_has_license"] = str(any("/licenses/LICENSE" in n for n in names))
    return message


def check(dist_dir: Path) -> list[str]:
    errors: list[str] = []
    versions: dict[str, str] = {}
    for dist in DISTS:
        wheels = sorted(dist_dir.glob(f"{dist}-*.whl"))
        if len(wheels) != 1:
            errors.append(f"{dist}: expected exactly one wheel in {dist_dir}, found {len(wheels)}")
            continue
        meta = _metadata(wheels[0])
        version = meta["Version"]
        versions[dist] = version
        if "+" in version:
            errors.append(f"{dist}: version {version} has a local segment; build from a clean v* tag")
        if meta["_has_license"] != "True":
            errors.append(f"{dist}: LICENSE is missing from the wheel")
        if not meta.get_payload():
            errors.append(f"{dist}: README long description is missing")
        if dist == "nvidia_vss_cli":
            wanted = f"nvidia-vss-core=={version}"
            if wanted not in (meta.get_all("Requires-Dist") or []):
                errors.append(f"{dist}: must require {wanted}, got {meta.get_all('Requires-Dist')}")
    if len(set(versions.values())) > 1:
        errors.append(f"core and cli versions differ: {versions}")
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    errors = check(Path(argv[1]))
    for error in errors:
        print(f"error: {error}", file=sys.stderr)
    if not errors:
        print("ok: wheels are publishable")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
