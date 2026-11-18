# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Semantic invariants of exact and person-consistent retrieval."""
import sys
from pathlib import Path
import unittest
import numpy as np
import torch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fusion_vector_engine import FusionVectorEngine


class FusionEvidenceTests(unittest.TestCase):
    def engine(self):
        e = FusionVectorEngine.__new__(FusionVectorEngine)
        e.device, e.nclips, e.ntracks = "cpu", 2, 4
        # Clip0 has two different people, one matching each atomic attribute.
        # Clip1 has one person matching BOTH attributes. Track3 is absent.
        e.vectors = {"frames": torch.tensor([[1., 0.], [0., 1.], [2**-.5, 2**-.5]]), "videos": torch.eye(2)}
        e.metadata = {"frames": {"clip": torch.tensor([0, 0, 1]), "track": torch.tensor([0, 1, 2])}, "videos": {"clip": torch.tensor([0, 1])}}
        e.track_clip = torch.tensor([0, 0, 1, 0])
        e.track_count = torch.ones(4)
        return e

    def test_conjunction_cannot_borrow_from_another_person(self):
        scores = self.engine().score_attributes(np.eye(2, dtype=np.float32))
        for name in ("attribute_min", "attribute_mean", "attribute_logprob"):
            self.assertGreater(scores[name][1], scores[name][0], name)

    def test_empty_track_never_produces_nan(self):
        scores = self.engine().score_attributes(np.eye(2, dtype=np.float32))
        self.assertTrue(all(np.isfinite(x).all() for x in scores.values()))

    def test_exact_frame_retrieval_is_clipwise_cosine_max(self):
        e = self.engine()
        q = np.array([1., 2.], np.float32)
        result = e.score(q, q, variants=False)
        expected_frames = e.vectors["frames"].numpy() @ (q / np.linalg.norm(q))
        np.testing.assert_allclose(result["frame_max"][0], [max(expected_frames[:2]), expected_frames[2]], atol=1e-6)


if __name__ == "__main__":
    unittest.main()
