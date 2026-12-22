# SPDX-FileCopyrightText: Copyright (c) 2026, NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_AUTO_CALIB_ROOT = Path(__file__).resolve().parent.parent
if str(_AUTO_CALIB_ROOT) not in sys.path:
    sys.path.insert(0, str(_AUTO_CALIB_ROOT))

from core.model_runner.setup.setup_models import DownloadError, download_file


class TestDownloadFile(unittest.TestCase):
    def test_download_uses_part_file_and_renames_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "weights" / "model.pt"
            seen_target = None

            def fake_check_call(cmd):
                nonlocal seen_target
                self.assertEqual(cmd[0], "wget")
                out_idx = cmd.index("-O") + 1
                seen_target = Path(cmd[out_idx])
                self.assertNotEqual(seen_target, dest)
                self.assertFalse(dest.exists())
                seen_target.write_bytes(b"complete-weights")
                return 0

            with mock.patch("subprocess.check_call", side_effect=fake_check_call):
                download_file("https://example.com/model.pt", dest)

            self.assertEqual(dest.read_bytes(), b"complete-weights")
            self.assertIsNotNone(seen_target)
            self.assertFalse(seen_target.exists())

    def test_curl_fallback_passes_fail_flag_and_writes_to_part_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "model.pt"
            curl_cmds = []

            def fake_check_call(cmd):
                if cmd[0] == "wget":
                    raise FileNotFoundError("wget not found")
                curl_cmds.append(cmd)
                out_idx = cmd.index("-o") + 1
                target = Path(cmd[out_idx])
                self.assertNotEqual(target, dest)
                target.write_bytes(b"curl-weights")
                return 0

            with mock.patch("subprocess.check_call", side_effect=fake_check_call):
                download_file("https://example.com/model.pt", dest)

            self.assertEqual(len(curl_cmds), 1)
            self.assertTrue(
                "--fail" in curl_cmds[0] or "-f" in curl_cmds[0],
                f"Expected --fail or -f in curl command: {curl_cmds[0]}",
            )
            self.assertEqual(dest.read_bytes(), b"curl-weights")
            self.assertFalse(dest.with_name(f"{dest.name}.part").exists())

    def test_keyboard_interrupt_cleans_up_part_file_and_does_not_create_dest(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "model.pt"

            def fake_check_call(cmd):
                out_idx = cmd.index("-O") + 1
                Path(cmd[out_idx]).write_bytes(b"partial")
                raise KeyboardInterrupt()

            with mock.patch("subprocess.check_call", side_effect=fake_check_call):
                with self.assertRaises(KeyboardInterrupt):
                    download_file("https://example.com/model.pt", dest)

            self.assertFalse(dest.exists())
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_failed_download_cleans_up_part_file_and_raises_download_error(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "model.pt"

            def fake_check_call(cmd):
                out_idx = cmd.index("-O") + 1
                Path(cmd[out_idx]).write_bytes(b"error-body")
                raise subprocess.CalledProcessError(8, cmd)

            with mock.patch("subprocess.check_call", side_effect=fake_check_call):
                with self.assertRaises(DownloadError):
                    download_file("https://example.com/model.pt", dest)

            self.assertFalse(dest.exists())
            self.assertEqual(list(Path(tmpdir).iterdir()), [])

    def test_urllib_fallback_writes_to_part_file_and_renames(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            dest = Path(tmpdir) / "model.pt"
            seen_target = None

            def fake_urlretrieve(url, filename):
                nonlocal seen_target
                seen_target = Path(filename)
                self.assertNotEqual(seen_target, dest)
                seen_target.write_bytes(b"urllib-weights")
                return (filename, None)

            with (
                mock.patch("subprocess.check_call", side_effect=FileNotFoundError),
                mock.patch("urllib.request.urlretrieve", side_effect=fake_urlretrieve),
            ):
                download_file("https://example.com/model.pt", dest)

            self.assertEqual(dest.read_bytes(), b"urllib-weights")
            self.assertIsNotNone(seen_target)
            self.assertFalse(seen_target.exists())


if __name__ == "__main__":
    unittest.main()
