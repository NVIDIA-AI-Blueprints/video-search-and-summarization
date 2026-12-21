#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Retag every GHCR image in a release set under one or more aliases.

Two aliases are published post-merge on ``develop``:

* ``develop-latest`` — the moving developer convenience alias.
* ``develop-<sha12>`` — an **immutable per-commit** tag. Publishing this for
  *every* GHCR image at every develop push tip is what lets a consumer derive a
  complete, correct coordinate set from the commit SHA alone, with no
  release-set manifest to fetch. That is the point of this script.

Two behaviours differ from the original build-only alias mover:

1. **Every GHCR entry is retagged, not just ``strategy == "build"``.** A tag set
   that skipped ``mirror`` / ``reuse-pinned`` entries would be incomplete at the
   commit, so a SHA-derived coordinate would 404 for those images. Entries are
   selected on evidence — a ``ghcr.io/`` repository plus a resolvable source
   reference — rather than on strategy, so coverage tracks what is *actually*
   published rather than a hardcoded list. That is 5 images today (vss-agent,
   vss-agent-ui, vss-alert-ms, vss-video-analytics-api, vss-behavior-analytics)
   and grows on its own as ``ghcr_build`` is enabled for the staged build
   entries. Non-GHCR pins (nvcr.io) cannot be retagged and are skipped;
   they are pinned in git at this commit and stay derivable from the repo.

2. **Tree-SHA gate.** ``--verify-tree-sha`` refuses to retag an image whose
   recorded ``source_tree_sha`` does not equal the tree hash of its source
   paths at ``<commit>`` (``check_container_tag_source.source_tree_sha``: a
   plain ``git rev-parse <commit>:<source_path>`` for one path).
   This makes the retag *absolute*: it asserts "this image was built from this
   commit's source" against git and the registry, never against the previous
   commit's tags. Entries with no ``source_tree_sha`` (``mirror`` entries carry
   an ``upstream_digest`` instead — their content does not come from repo
   source) have nothing repo-side to compare and pass the gate unverified.

Retag inputs use the recorded immutable digest whenever available. Unchanged
entries without one resolve their source-tree tag once per invocation and use
that digest for every alias.

The gate fails **closed**: a mismatch raises rather than publishing a tag that
would misrepresent provenance. An incomplete tag set is visible and recoverable;
a wrong one is neither.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_container_tag_source import source_paths_of, source_tree_sha  # noqa: E402

DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
ALIAS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
# Refs whose candidate set may be retagged. develop publishes develop-<sha12>;
# a PR branch publishes pr-<N>-<sha12>, and both need every GHCR image present
# or a consumer deriving a coordinate from the ref 404s on the untouched ones.
RETAGGABLE_REF_RE = re.compile(r"^(?:develop|pull-request/\d+)$")
TREE_RE = re.compile(r"^[0-9a-f]{40}$")
Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class AliasUpdate:
    name: str
    source: str
    target: str
    digest: str


def _retaggable(image: dict) -> bool:
    """Select GHCR entries, including unchanged images without a digest.

    Recorded digests are used directly. Digestless entries resolve a source-tree
    tag once before publication, preserving coverage on no-change commits.
    """
    repository = str(image.get("image") or "")
    return repository.startswith("ghcr.io/") and bool(image.get("tag"))


def alias_plan(
    release_set: dict, alias: str, tree_sources: dict[str, str] | None = None
) -> list[AliasUpdate]:
    if not ALIAS_RE.fullmatch(alias):
        raise ValueError(f"invalid alias {alias!r}")
    ref = str(release_set.get("source", {}).get("ref") or "")
    if not RETAGGABLE_REF_RE.fullmatch(ref):
        raise ValueError(
            f"refusing to retag from ref {ref!r}; expected develop or pull-request/<N>"
        )

    updates: list[AliasUpdate] = []
    for image in release_set.get("images", []):
        if not _retaggable(image):
            continue
        repository = str(image.get("image") or "")
        tag = str(image.get("tag") or "")
        digest = str(image.get("digest") or "")
        name = str(image.get("name") or "")
        if not tag:
            raise ValueError(f"{name}: incomplete immutable coordinate")
        # A source-tree tag can be republished by a concurrent build with a
        # different manifest digest (for example, provenance differs). Preserve
        # the exact image recorded by this run instead of resolving that tag.
        if digest:
            if not DIGEST_RE.fullmatch(digest):
                raise ValueError(f"{name}: malformed release-set digest {digest!r}")
            source = f"{repository}@{digest}"
        else:
            # Unchanged entries may not have a recorded digest. Resolve their
            # source-tree tag once in advance(), then publish by digest too.
            content_tag = (tree_sources or {}).get(name)
            if not content_tag:
                raise ValueError(
                    f"{name}: no content tag for this commit's source tree; "
                    "cannot retag without an immutable source"
                )
            source = f"{repository}:{content_tag}"
        target_tag = f"{alias}{image.get('tag_suffix') or ''}"
        if not ALIAS_RE.fullmatch(target_tag):
            raise ValueError(f"{name}: invalid variant alias {target_tag!r}")
        updates.append(
            AliasUpdate(
                name=name,
                source=source,
                target=f"{repository}:{target_tag}",
                digest=digest,
            )
        )
    if not updates:
        raise ValueError("release set has no retaggable GHCR entries")
    return sorted(updates, key=lambda item: item.name)


def git_tree_sha(repo_root: Path, commit: str, source_path: str) -> str | None:
    """The image's source tree SHA at ``commit``, or None when a path is absent.

    ``source_path`` is the release-set entry's value: one path, or several
    joined by commas for an image whose Dockerfile COPYs from more than one
    place. The definition is ``check_container_tag_source.source_tree_sha`` --
    the same one the build labelled the image with, or the gate compares
    different things and refuses every retag.
    """
    return source_tree_sha(repo_root, commit, source_paths_of(source_path))


def tree_sources(
    release_set: dict,
    repo_root: Path,
    commit: str,
    tree_reader: Callable[[Path, str, str], str | None] = git_tree_sha,
) -> dict[str, str]:
    """``{image name: tree-<tree_sha>}`` for entries built from repo source.

    Used only when an entry has no recorded digest. Each tag is resolved to a
    digest before publishing any alias; builds may republish a source-tree tag
    with different provenance. Never fall back to a moving branch alias.
    """
    sources: dict[str, str] = {}
    for image in release_set.get("images", []):
        if not _retaggable(image):
            continue
        source_path = image.get("source_path")
        if not source_path:
            continue  # mirror entries carry no repo source
        tree_sha = tree_reader(repo_root, commit, str(source_path))
        if tree_sha:
            suffix = str(image.get("tag_suffix") or "")
            sources[str(image.get("name") or "")] = f"tree-{tree_sha}{suffix}"
    return sources


def verify_tree_shas(
    release_set: dict,
    repo_root: Path,
    commit: str,
    tree_reader: Callable[[Path, str, str], str | None] = git_tree_sha,
) -> list[str]:
    """Return a report line per checked entry; raise on any mismatch.

    Only entries that both declare a ``source_path`` and record a
    ``source_tree_sha`` can be verified. Everything else is reported as
    unverified and allowed through — see the module docstring.
    """
    report: list[str] = []
    mismatches: list[str] = []
    for image in release_set.get("images", []):
        if not _retaggable(image):
            continue
        name = str(image.get("name") or "")
        recorded = image.get("source_tree_sha")
        source_path = image.get("source_path")
        if not recorded or not source_path:
            report.append(f"{name}: no source_tree_sha recorded; retag unverified")
            continue
        expected = tree_reader(repo_root, commit, str(source_path))
        if expected is None:
            mismatches.append(
                f"{name}: {source_path!r} does not resolve to a tree at {commit}"
            )
            continue
        if expected != str(recorded):
            mismatches.append(
                f"{name}: source_tree_sha {recorded} != {commit}:{source_path} "
                f"tree {expected} — image was not built from this commit's source"
            )
            continue
        report.append(f"{name}: source_tree_sha matches {commit}:{source_path}")
    if mismatches:
        raise RuntimeError(
            "tree-SHA gate refused the retag:\n  " + "\n  ".join(mismatches)
        )
    return report


def command_runner(command: list[str]) -> str:
    result = subprocess.run(command, text=True, capture_output=True)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(
            f"{command[0]} failed with exit {result.returncode}: {detail[:500]}"
        )
    return result.stdout.strip()


def created_digest(metadata_file: Path) -> str:
    """Digest of the manifest ``imagetools create`` just wrote, read from its
    ``--metadata-file`` output (``containerimage.descriptor.digest``).

    This is a local file produced by the create itself, so it is immune to the
    registry's read-after-write lag. Fails closed: a create that succeeded but
    left no usable metadata broke the buildx contract, and reporting a digest
    we did not observe would misrepresent what was published."""
    try:
        metadata = json.loads(metadata_file.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"imagetools create left no usable metadata at {metadata_file}: {exc}"
        ) from exc
    digest = str((metadata.get("containerimage.descriptor") or {}).get("digest") or "")
    if not DIGEST_RE.fullmatch(digest):
        raise RuntimeError(
            f"imagetools create metadata carries no valid digest: {digest!r}"
        )
    return digest


def advance(
    update: AliasUpdate,
    runner: Runner = command_runner,
    resolved_sources: dict[str, str] | None = None,
) -> None:
    # Reuse a digest lookup across aliases so a concurrent tag publication
    # cannot make this invocation publish two different images for one entry.
    resolved_sources = resolved_sources if resolved_sources is not None else {}
    source = resolved_sources.get(update.source, update.source)
    if not update.digest and update.source not in resolved_sources:
        observed = runner(
            [
                "docker",
                "buildx",
                "imagetools",
                "inspect",
                source,
                "--format",
                "{{json .Manifest}}",
            ]
        )
        digest = str(json.loads(observed).get("digest") or "")
        if not DIGEST_RE.fullmatch(digest):
            raise RuntimeError(
                f"{update.name}: source tag resolved to invalid digest {digest!r}"
            )
        # Pin the lookup before the write: a concurrent publisher must not
        # change which manifest is used between inspect and create.
        repository = source.rsplit(":", 1)[0]
        source = f"{repository}@{digest}"
        resolved_sources[update.source] = source

    # The created digest comes from the buildx metadata file, never from
    # inspecting the fresh target tag: GHCR reads are eventually consistent
    # right after a write, so a post-create inspect can return the old
    # manifest (or 404) and fail a retag that actually succeeded.
    with tempfile.TemporaryDirectory(prefix="ghcr-alias-") as scratch:
        metadata_file = Path(scratch) / "create-metadata.json"
        runner(
            [
                "docker",
                "buildx",
                "imagetools",
                "create",
                "--metadata-file",
                str(metadata_file),
                "--tag",
                update.target,
                source,
            ]
        )
        digest = created_digest(metadata_file)

    # A single-platform manifest may be wrapped in a new index by create.
    # Report its actual digest; the input was pinned before the write.
    print(f"[ghcr-alias] {update.name}: {update.target} -> {digest}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-set", type=Path, required=True)
    parser.add_argument(
        "--alias",
        action="append",
        default=None,
        help="alias to publish; repeat for several (default: develop-validated)",
    )
    parser.add_argument(
        "--verify-tree-sha",
        action="store_true",
        help="refuse to retag when a recorded source_tree_sha does not match git",
    )
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--commit", default="HEAD")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    aliases = args.alias or ["develop-validated"]
    release_set = json.loads(args.release_set.read_text())

    if args.verify_tree_sha:
        for line in verify_tree_shas(release_set, args.repo_root, args.commit):
            print(f"[ghcr-alias] gate {line}")

    content = tree_sources(release_set, args.repo_root, args.commit)
    for name, tag in sorted(content.items()):
        print(f"[ghcr-alias] {name}: content source {tag}")

    resolved_sources: dict[str, str] = {}
    for alias in aliases:
        for update in alias_plan(release_set, alias, content):
            print(f"[ghcr-alias] {update.source} -> {update.target}")
            if not args.dry_run:
                advance(update, resolved_sources=resolved_sources)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(
            f"[ghcr-alias] ERROR {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        raise
