"""Regression tests: AW binaries must never be deleted on checksum mismatch."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from system_sl.services import aw_binaries, aw_provider


class PreserveOnMismatchTests(unittest.TestCase):
    def test_source_mismatch_keeps_installed_binary(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest_dir = root / "bin"
            dest_dir.mkdir()
            dest = dest_dir / "aw-server-rust"
            dest.write_text("old-good\n", encoding="utf-8")
            dest.chmod(0o755)
            dest2 = dest_dir / "aw-awatcher"
            dest2.write_text("old-good-2\n", encoding="utf-8")
            dest2.chmod(0o755)
            source_dir = root / "src"
            source_dir.mkdir()
            for n in aw_binaries.BINARY_NAMES:
                (source_dir / n).write_text("different-bytes\n", encoding="utf-8")
            manifest = {
                "binaries": {
                    "x86_64": {n: {"sha256": "0" * 64} for n in aw_binaries.BINARY_NAMES}
                }
            }
            with (
                mock.patch.object(aw_binaries, "arch_key", return_value="x86_64"),
                mock.patch.object(aw_binaries, "load_manifest", return_value=manifest),
                mock.patch.object(
                    aw_binaries, "find_bundled", side_effect=lambda n: source_dir / n
                ),
                mock.patch.object(aw_binaries, "installed_bin_dir", return_value=dest_dir),
            ):
                ready = aw_binaries.ensure_binaries(force=True)
            self.assertTrue(dest.is_file())
            self.assertEqual(dest.read_text(encoding="utf-8"), "old-good\n")
            self.assertEqual(ready.get("aw-server-rust"), dest)

    def test_external_detection_falls_back_to_managed_port(self):
        settings = {
            "mode": "external",
            "external_url": "http://127.0.0.1:5600",
            "port": 5611,
        }
        with (
            mock.patch.object(
                aw_provider,
                "probe_server",
                side_effect=lambda url, timeout=1.0: url.endswith(":5611"),
            ),
            mock.patch.object(aw_provider, "_managed_installed", return_value=False),
            mock.patch.object(aw_provider, "find_system_binary", return_value=None),
        ):
            det = aw_provider.detect_aw(settings)
        self.assertTrue(det.server_running)
        self.assertTrue(str(det.server_url).endswith(":5611"))


if __name__ == "__main__":
    unittest.main()
