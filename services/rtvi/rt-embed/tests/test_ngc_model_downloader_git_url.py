# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Check the model directory name derived from a git URL."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


DOWNLOADER = (
    Path(__file__).resolve().parents[1] / "src/vlm_pipeline/ngc_model_downloader.py"
)
spec = importlib.util.spec_from_file_location("ngc_model_downloader", DOWNLOADER)
downloader = importlib.util.module_from_spec(spec)
spec.loader.exec_module(downloader)


class GitUrlModelNameTest(unittest.TestCase):
    def test_git_url_suffix_removal_keeps_trailing_name_characters(self):
        cases = {
            "https://example.com/org/llama-vit.git": "llama-vit",
            "https://example.com/org/llama-vit": "llama-vit",
            "https://example.com/org/model.git": "model",
        }
        for url, expected in cases.items():
            with (
                tempfile.TemporaryDirectory() as cache,
                patch.object(downloader.subprocess, "run"),
            ):
                self.assertEqual(
                    downloader.download_model_git(url, cache),
                    str(Path(cache) / expected),
                )


if __name__ == "__main__":
    unittest.main()
