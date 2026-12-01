"""Release construction is offline; staging never updates an existing release."""

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "stage_preclaim", ROOT / "scripts/stage-preclaim.py"
)
stage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(stage)


class PreclaimReleaseTest(unittest.TestCase):
    def test_stage_preserves_runtime_bytes_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            releases = Path(directory)
            previous_umask = os.umask(0o077)
            try:
                package = stage.stage(releases)
            finally:
                os.umask(previous_umask)
            self.assertEqual(package.stat().st_mode & 0o777, 0o755)
            hashes = json.loads((package / "release.json").read_text())
            self.assertEqual(set(hashes), set(stage.FILES))
            for name, digest in hashes.items():
                data = (package / name).read_bytes()
                self.assertEqual(data, (stage.SOURCE / name).read_bytes())
                self.assertEqual(hashlib.sha256(data).hexdigest(), digest)
                self.assertEqual((package / name).stat().st_mode & 0o222, 0)
            with self.assertRaises(FileExistsError):
                stage.stage(releases)
            result = subprocess.run(
                [sys.executable, "-I", str(package / "lifecycle.py"), "--help"],
                check=False,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("check-installation", result.stdout)

    def test_partial_stage_has_no_completion_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(Path, "write_bytes", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                stage.stage(Path(directory))
            packages = list(Path(directory).iterdir())
            self.assertEqual(len(packages), 1)
            self.assertFalse((packages[0] / "release.json").exists())
            with self.assertRaises(FileExistsError):
                stage.stage(Path(directory))

    def test_manifest_failure_does_not_publish_completion(self):
        chmod = Path.chmod

        def fail_manifest(path, mode):
            if path.name == ".release.json.tmp":
                raise OSError("manifest permissions failed")
            chmod(path, mode)

        with tempfile.TemporaryDirectory() as directory:
            with patch.object(Path, "chmod", fail_manifest), self.assertRaises(OSError):
                stage.stage(Path(directory))
            (package,) = Path(directory).iterdir()
            self.assertTrue((package / ".release.json.tmp").exists())
            self.assertFalse((package / "release.json").exists())


if __name__ == "__main__":
    unittest.main()
