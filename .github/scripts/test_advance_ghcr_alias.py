#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2025-2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from advance_ghcr_alias import (  # noqa: E402
    advance,
    alias_plan,
    tree_sources,
    verify_tree_shas,
)

DIGEST = "sha256:" + "1" * 64
# Content tags are needed only for unchanged entries without a recorded digest.
ALL_CONTENT = {
    "vss-agent": "tree-" + "a" * 40,
    "vss-rt-cv": "tree-" + "c" * 40,
    "vss-alert-ms": "tree-" + "d" * 40,
}
MIRROR_DIGEST = "sha256:" + "2" * 64
REUSE_DIGEST = "sha256:" + "3" * 64
TREE = "a" * 40
OTHER_TREE = "b" * 40


def release_set(ref: str = "develop") -> dict:
    return {
        "source": {"ref": ref},
        "images": [
            {
                "name": "vss-agent",
                "strategy": "build",
                "image": "ghcr.io/nvidia-ai-blueprints/vss/vss-agent",
                "tag": "develop-deadbeef1234",
                "digest": DIGEST,
                "source_path": "services/agent",
                "source_tree_sha": TREE,
            },
            {
                # mirror: lives in GHCR, no repo source to compare against
                "name": "vss-rt-cv",
                "strategy": "mirror",
                "image": "ghcr.io/nvidia-ai-blueprints/vss/vss-rt-cv",
                "tag": "develop-deadbeef1234",
                "digest": MIRROR_DIGEST,
                "upstream_digest": "sha256:" + "9" * 64,
            },
            {
                # reuse-pinned but resolved in GHCR: must still be retagged, or
                # the SHA-derived coordinate set is incomplete at this commit
                "name": "vss-alert-ms",
                "strategy": "reuse-pinned",
                "image": "ghcr.io/nvidia-ai-blueprints/vss/vss-alert-ms",
                "tag": "develop-cafebabe5678",
                "digest": REUSE_DIGEST,
            },
            {
                # external pin at nvcr.io — cannot be retagged, stays derivable from git
                "name": "vss-configurator",
                "strategy": "reuse-pinned",
                "image": "nvcr.io/nvidia/vss-core/vss-configurator",
                "tag": "3.2.1",
                "digest": None,
            },
        ],
    }


class AliasPlanTest(unittest.TestCase):
    def test_plan_covers_every_resolved_ghcr_entry(self):
        plan = alias_plan(release_set(), "develop-latest", ALL_CONTENT)
        self.assertEqual(
            [item.name for item in plan],
            ["vss-agent", "vss-alert-ms", "vss-rt-cv"],
        )

    def test_mirror_and_reuse_pinned_are_no_longer_skipped(self):
        names = {
            item.name
            for item in alias_plan(release_set(), "develop-latest", ALL_CONTENT)
        }
        self.assertIn("vss-rt-cv", names)
        self.assertIn("vss-alert-ms", names)

    def test_non_ghcr_pin_is_excluded(self):
        names = {
            item.name
            for item in alias_plan(release_set(), "develop-latest", ALL_CONTENT)
        }
        self.assertNotIn("vss-configurator", names)

    def test_non_ghcr_entry_without_digest_stays_excluded(self):
        data = release_set()
        names = {item.name for item in alias_plan(data, "develop-latest", ALL_CONTENT)}
        self.assertNotIn("vss-configurator", names)

    def test_sha_alias_targets_every_image(self):
        plan = alias_plan(release_set(), "develop-deadbeef1234", ALL_CONTENT)
        self.assertTrue(
            all(item.target.endswith(":develop-deadbeef1234") for item in plan)
        )

    def test_variant_alias_keeps_shared_repository_and_adds_suffix(self):
        data = release_set()
        variant = {
            **data["images"][0],
            "name": "vss-agent-sbsa",
            "image": "ghcr.io/nvidia-ai-blueprints/vss/vss-agent",
            "tag": "develop-deadbeef1234-sbsa",
            "tag_suffix": "-sbsa",
        }
        data["images"].append(variant)
        content = {
            **ALL_CONTENT,
            "vss-agent-sbsa": "tree-" + "a" * 40 + "-sbsa",
        }
        by_name = {
            item.name: item for item in alias_plan(data, "develop-latest", content)
        }
        update = by_name["vss-agent-sbsa"]
        self.assertEqual(
            update.source,
            "ghcr.io/nvidia-ai-blueprints/vss/vss-agent@" + DIGEST,
        )
        self.assertEqual(
            update.target,
            "ghcr.io/nvidia-ai-blueprints/vss/vss-agent:develop-latest-sbsa",
        )

    def test_pull_request_ref_is_accepted(self):
        """A PR branch publishes pr-<N>-* and needs the same complete coverage."""
        plan = alias_plan(
            release_set("pull-request/1190"), "pr-1190-abc123abc123", ALL_CONTENT
        )
        self.assertEqual(len(plan), 3)
        self.assertTrue(
            all(item.target.endswith(":pr-1190-abc123abc123") for item in plan)
        )

    def test_unexpected_ref_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "expected develop or pull-request"):
            alias_plan(release_set("refs/heads/random"), "develop-validated")

    def test_malformed_pull_request_ref_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "expected develop or pull-request"):
            alias_plan(release_set("pull-request/abc"), "develop-validated")

    def test_empty_plan_is_rejected(self):
        data = release_set()
        data["images"] = [data["images"][-1]]
        with self.assertRaisesRegex(ValueError, "no retaggable GHCR entries"):
            alias_plan(data, "develop-latest", ALL_CONTENT)


class TreeShaGateTest(unittest.TestCase):
    def test_matching_tree_sha_passes(self):
        report = verify_tree_shas(
            release_set(), Path("/repo"), "abc123", lambda *_: TREE
        )
        self.assertTrue(
            any("vss-agent" in line and "matches" in line for line in report)
        )

    def test_mismatched_tree_sha_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "not built from this commit"):
            verify_tree_shas(
                release_set(), Path("/repo"), "abc123", lambda *_: OTHER_TREE
            )

    def test_unresolvable_source_path_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, "does not resolve to a tree"):
            verify_tree_shas(release_set(), Path("/repo"), "abc123", lambda *_: None)

    def test_entry_without_source_tree_sha_is_unverified_not_failed(self):
        report = verify_tree_shas(
            release_set(), Path("/repo"), "abc123", lambda *_: TREE
        )
        self.assertTrue(
            any("vss-rt-cv" in line and "unverified" in line for line in report)
        )

    def test_non_ghcr_entries_are_not_gated(self):
        report = verify_tree_shas(
            release_set(), Path("/repo"), "abc123", lambda *_: TREE
        )
        self.assertFalse(any("vss-configurator" in line for line in report))


class AdvanceTest(unittest.TestCase):
    def _update(self):
        return alias_plan(release_set(), "develop-abc123abc123", ALL_CONTENT)[0]

    def _digestless_update(self):
        data = release_set()
        for image in data["images"]:
            if image["image"].startswith("ghcr.io/"):
                image["digest"] = None
        return alias_plan(data, "develop-abc123abc123", ALL_CONTENT)[0]

    @staticmethod
    def _runner(commands, source_digest=DIGEST, write_metadata=True):
        """Fake runner that records commands and honours --metadata-file the
        way buildx does: the created digest is written to the file named in
        the create command, never returned on stdout."""

        def runner(command: list[str]) -> str:
            commands.append(command)
            if "create" in command:
                if write_metadata:
                    path = Path(command[command.index("--metadata-file") + 1])
                    path.write_text(
                        json.dumps({"containerimage.descriptor": {"digest": DIGEST}})
                    )
                return ""
            return json.dumps({"digest": source_digest})

        return runner

    def test_recorded_digest_is_used_without_resolving_shared_tree_tag(self):
        commands: list[list[str]] = []
        advance(self._update(), self._runner(commands, source_digest=MIRROR_DIGEST))
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0][3], "create")
        self.assertEqual(
            commands[0][-1], "ghcr.io/nvidia-ai-blueprints/vss/vss-agent@" + DIGEST
        )

    def test_digestless_entry_is_pinned_between_inspect_and_create(self):
        commands: list[list[str]] = []
        advance(
            self._digestless_update(),
            self._runner(commands, source_digest=REUSE_DIGEST),
        )
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0][3], "inspect")
        self.assertTrue(commands[0][4].endswith(f":tree-{TREE}"))
        self.assertEqual(commands[1][3], "create")
        self.assertTrue(commands[1][-1].endswith("@" + REUSE_DIGEST))
        self.assertIn("--metadata-file", commands[1])

    def test_digestless_source_is_resolved_once_across_aliases(self):
        commands: list[list[str]] = []
        resolved: dict[str, str] = {}
        update = self._digestless_update()
        advance(update, self._runner(commands, source_digest=REUSE_DIGEST), resolved)
        advance(update, self._runner(commands, source_digest=MIRROR_DIGEST), resolved)
        self.assertEqual([c[3] for c in commands], ["inspect", "create", "create"])
        self.assertEqual(commands[1][-1], commands[2][-1])
        self.assertTrue(commands[2][-1].endswith("@" + REUSE_DIGEST))

    def test_digestless_invalid_resolution_fails_before_any_write(self):
        commands: list[list[str]] = []
        with self.assertRaisesRegex(RuntimeError, "invalid digest"):
            advance(self._digestless_update(), self._runner(commands, source_digest=""))
        self.assertEqual(len(commands), 1)

    def test_missing_create_metadata_fails_closed(self):
        """A create that succeeds but writes no metadata broke the buildx
        contract; reporting an unobserved digest would misrepresent the
        publish."""
        commands: list[list[str]] = []
        with self.assertRaisesRegex(RuntimeError, "no usable metadata"):
            advance(
                self._digestless_update(), self._runner(commands, write_metadata=False)
            )


class TreeSourceTest(unittest.TestCase):
    """Resolve unchanged source trees without falling back to a branch alias."""

    def _digestless(self):
        data = release_set()
        for image in data["images"]:
            if image["image"].startswith("ghcr.io/"):
                image.update(digest=None, tag="develop-latest")
        return data

    def test_entries_with_repo_source_get_a_content_tag(self):
        found = tree_sources(
            self._digestless(), Path("/repo"), "abc123", lambda *_: TREE
        )
        self.assertEqual(found.get("vss-agent"), f"tree-{TREE}")

    def test_variant_content_tag_includes_suffix(self):
        data = self._digestless()
        variant = {
            **data["images"][0],
            "name": "vss-agent-sbsa",
            "tag_suffix": "-sbsa",
        }
        data["images"].append(variant)
        found = tree_sources(data, Path("/repo"), "abc123", lambda *_: TREE)
        self.assertEqual(found["vss-agent-sbsa"], f"tree-{TREE}-sbsa")

    def test_mirror_entry_without_source_path_has_none(self):
        found = tree_sources(
            self._digestless(), Path("/repo"), "abc123", lambda *_: TREE
        )
        self.assertNotIn("vss-rt-cv", found)  # mirror: no source_path

    def test_plan_prefers_the_content_tag_over_the_moving_alias(self):
        data = self._digestless()
        plan = {
            i.name: i.source
            for i in alias_plan(data, "develop-abc123abc123", ALL_CONTENT)
        }
        self.assertTrue(plan["vss-agent"].endswith(":" + ALL_CONTENT["vss-agent"]))

    def test_recorded_digest_wins_over_concurrently_republished_tree_tag(self):
        data = release_set()
        # Another run can publish the same tree tag with different provenance.
        content = {**ALL_CONTENT, "vss-agent": "tree-" + OTHER_TREE}
        plan = {i.name: i.source for i in alias_plan(data, "develop-latest", content)}
        self.assertEqual(plan["vss-agent"], data["images"][0]["image"] + "@" + DIGEST)

    def test_recorded_digests_do_not_require_content_tags(self):
        self.assertEqual(len(alias_plan(release_set(), "develop-latest", {})), 3)

    def test_invalid_recorded_digest_does_not_fall_back_to_a_tag(self):
        data = release_set()
        data["images"][0]["digest"] = "sha256:invalid"
        with self.assertRaisesRegex(ValueError, "malformed release-set digest"):
            alias_plan(data, "develop-latest", ALL_CONTENT)

    def test_missing_content_tag_for_digestless_entry_refuses_to_plan(self):
        with self.assertRaisesRegex(ValueError, "no content tag"):
            alias_plan(self._digestless(), "develop-latest", {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
