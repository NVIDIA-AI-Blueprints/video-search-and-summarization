# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Regression checks for the PAS gate and optional checks of retained evidence."""

import csv
import json
import math
import os
from pathlib import Path
from statistics import mean
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_pas_parity as gate
from flows.clip_metrics import gallery_sensors, summarize


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = Path(tmp.name)
        self.manifest = self.run / "ingestion.json"
        self.capture = self.run / "captures/attribute-only/pas_0001.json"
        self.capture.parent.mkdir(parents=True)
        self.query = {
            "query_id": "pas_0001",
            "query": "a person walking",
            "query_domain": "pas",
            "resolved_attributes": {"action": "walking"},
            "frame_supported_track_uids": ["c0::track_0", "c1::track_0"],
            "relevant_clip_ids": ["c0", "c1"],
        }
        clips = [
            {"dataset_id": f"c{i}", "sensor_id": f"s{i}", "filename": f"c{i}.mp4", "sha256": str(i)}
            for i in range(10)
        ]
        self.write(self.manifest, {"complete": True, "clips": clips})
        self.write(self.run / "queries.json", {"queries": [self.query]})
        identity = {
            "execution_backend": "sdk",
            "modes": ["attribute-only"],
            "top_k_values": [10],
            "multi_k": False,
        }
        scope = {"timestamp_start": "start", "timestamp_end": "end"}
        self.write(self.run / "identity.json", {
            **identity, "attribute_gallery": "native-index", "queries": 1, "gallery": 10,
            "query_ids": ["pas_0001"], "scope": scope,
            "input_sha256": {str(self.manifest): gate.sha256(self.manifest.read_bytes())},
        })
        self.write(self.run / "complete.json", {
            **identity, "queries_per_mode": 1, "all_modes_complete": True,
            "registered_gallery_unchanged": True, "measured_retrieval_calls": 1,
        })
        self.record = {
            "query_id": "pas_0001", "stage": "measured", "path": "attribute",
            "execution_backend": "sdk", "exit_code": 0, "k": 10,
            "payload": {**scope, "attributes": [self.query["query"]], "top_k": 10,
                        "source_type": "video_file"},
            "data": [{"sensor_id": "s0"}, {"sensor_id": "s0"}, {"sensor_id": "s3"}],
            "score": {"ap_at_10": 1.0},
        }
        self.write(self.capture, self.record)
        reference = gate.Reference(
            1, 10, 2, 0.500000001, gate.cohort_digest([self.query]), gate.gallery_digest(clips)
        )
        self.enterContext(patch.dict(gate.REFERENCES, {"test": reference}))

    @staticmethod
    def write(path, value):
        path.write_text(json.dumps(value))

    def evaluate(self):
        return gate.check_capture(self.run, self.manifest, "test")

    def test_compares_before_converting_to_percent(self):
        target = gate.REFERENCES["subset"].clip_map
        below = math.nextafter(target, 0)
        self.assertEqual(gate.comparison("subset", below, "test")["status"], "shortfall")
        self.assertEqual(gate.comparison("subset", target, "test")["status"], "target_met")

    def test_rescores_hits_and_keeps_missing_positives_in_denominator(self):
        report = self.evaluate()
        self.assertEqual(report["status"], "shortfall")
        self.assertEqual(report["measured_percent"], 50)
        self.assertEqual(report["diagnostics"]["returned_clip_depths"], {2: 1})
        self.record["data"].append({"sensor_id": "s1"})
        self.write(self.capture, self.record)
        self.assertEqual(self.evaluate()["status"], "target_met")

    def test_rejects_same_size_cohort_with_swapped_positive(self):
        self.query["relevant_clip_ids"][1] = "c2"
        self.write(self.run / "queries.json", {"queries": [self.query]})
        with self.assertRaisesRegex(ValueError, "frame-supported positives"):
            self.evaluate()

    def test_rejects_same_size_gallery_with_changed_video(self):
        manifest = gate.read_json(self.manifest)
        manifest["clips"][0]["sha256"] = "different"
        self.write(self.manifest, manifest)
        with self.assertRaisesRegex(ValueError, "media hashes"):
            self.evaluate()

    def test_rejects_rewritten_query_and_foreign_capture(self):
        self.record["payload"]["attributes"] = ["a person"]
        self.write(self.capture, self.record)
        with self.assertRaisesRegex(ValueError, "original-text"):
            self.evaluate()
        self.write(self.capture.with_name("extra.json"), {})
        with self.assertRaisesRegex(ValueError, "foreign query"):
            self.evaluate()


@unittest.skipUnless(os.environ.get("VSS_PAS_EVIDENCE_ROOT"), "Retained runs not configured")
class EvidenceTests(unittest.TestCase):
    root = Path(os.environ.get("VSS_PAS_EVIDENCE_ROOT", "."))

    def test_direct_csv_targets_and_every_positive_count(self):
        for split, reference in gate.REFERENCES.items():
            with self.subTest(split=split):
                directory = self.root / gate.DIRECT_RUN / f"tao-fp32-{split}-scores"
                queries = gate.direct_queries(directory / "frame_supported_ground_truth.jsonl")
                gate.check_cohort(queries, reference)
                counts = {q["query_id"]: len(q["relevant_clip_ids"]) for q in queries}
                self.assertEqual(sum(counts.values()), reference.positive_pairs)
                with (directory / "summary_metrics.csv").open(newline="") as stream:
                    [overall] = [
                        r for r in csv.DictReader(stream)
                        if r["unit"] == "clip" and r["tier"] == "overall"
                    ]
                self.assertEqual(overall["model"], "tao-fp32")
                self.assertEqual(int(overall["gallery_size"]), reference.clips)
                self.assertEqual(int(overall["valid_queries"]), reference.queries)
                self.assertEqual(float(overall["mAP"]), reference.clip_map)
                with (directory / "per_query_metrics.csv").open(newline="") as stream:
                    per_query = [r for r in csv.DictReader(stream) if r["unit"] == "clip"]
                self.assertEqual(len(per_query), reference.queries)
                self.assertEqual({r["query_id"]: int(r["R"]) for r in per_query}, counts)
                self.assertTrue(math.isclose(
                    mean(float(r["AP"]) for r in per_query), reference.clip_map, abs_tol=1e-15,
                    rel_tol=0,
                ))

    def test_qualified_full_shortfall(self):
        report = gate.archived_full(self.root)
        self.assertEqual(report["status"], "shortfall")
        self.assertAlmostEqual(report["measured_percent"], 55.74648914512193, places=12)
        self.assertAlmostEqual(report["delta_pp"], -0.33979898640121, places=12)

    def test_prior_lookup_diagnostic(self):
        results = self.root / "20261123-0519-native-siglip-parity/results"
        row = "forced-native-attribute-pooled14"
        previous = results / "top40_center-8" / row
        score = gate.read_json(previous / "independent-split-score.json")["full"]
        self.assertEqual(score["queries"], 2316)
        self.assertEqual(score["mAP_percent"], 55.85007310007653)
        coverage = gate.read_json(previous / "scores.json")["coverage"]
        missing = coverage["unreturned_by_route"]["attribute"]
        self.assertEqual(len(missing), 4)
        self.assertEqual(set(missing.values()), {2316})

    def test_archived_80_clip_frames_only_diagnostic(self):
        vss_root = self.root.resolve().parents[1]
        run = vss_root / "fusion-search-improvements/runs/20261104-1949-frames-only-rows600"
        clips = gate.read_json(run / "benchmark/ingestion.json")["clips"]
        reference = gate.REFERENCES["subset"]
        self.assertEqual(gate.gallery_digest(clips), reference.gallery_sha256)
        direct = self.root / gate.DIRECT_RUN / "tao-fp32-subset-scores"
        queries = gate.direct_queries(direct / "frame_supported_ground_truth.jsonl")
        gate.check_cohort(queries, reference)
        sources = {
            item["sensor"] for item in
            gate.read_json(run / "benchmark/ingestion-readiness.json")["per_video"]
        }
        self.assertEqual(len(sources), reference.clips)
        captures = {}
        for query in queries:
            qid = query["query_id"]
            capture = gate.read_json(run / "captures/attribute" / f"{qid}.json")
            self.assertEqual(capture["query_id"], qid)
            self.assertEqual(capture["query"], query["query"])
            self.assertEqual(capture["route"], "attribute")
            self.assertEqual(capture["payload"]["original_query"], query["query"])
            self.assertEqual(set(capture["payload"]["video_sources"]), sources)
            self.assertEqual(capture["payload"]["top_k"], reference.clips)
            self.assertTrue(capture["payload"]["frames_only"])
            captures[qid] = {"exit_code": 0, "data": capture["data"]}
        result = summarize(queries, captures, gallery_sensors(clips), k=reference.clips)
        self.assertEqual({row["unique_clips"] for row in result["rows"]}, {79})
        self.assertAlmostEqual(result["summary"]["pas"]["mAP@80_percent"], 65.45780756374555)


if __name__ == "__main__":
    unittest.main()
