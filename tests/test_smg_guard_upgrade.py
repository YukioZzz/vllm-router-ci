"""Staging contract; live holder/systemd qualification remains a rollout check."""

import hashlib
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "stage_smg_guard", ROOT / "scripts/stage-smg-guard.py"
)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class GuardUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source, self.releases = self.root / "source", self.root / "releases"
        self.source.mkdir()
        self.releases.mkdir()
        self.original = b"#!/bin/bash\necho before\n"
        self.holder = self.source / "amd-ci-hold-host-lease"
        self.holder.write_bytes(self.original)
        self.patch = self.root / "guard.patch"
        self.patch.write_text(
            "--- a/amd-ci-hold-host-lease\n+++ b/amd-ci-hold-host-lease\n"
            "@@ -1,2 +1,2 @@\n #!/bin/bash\n-echo before\n+echo after\n"
        )
        for name, value in {
            "EXPECTED": {self.holder.name: hashlib.sha256(self.original).hexdigest()},
            "PATCH": self.patch,
        }.items():
            override = patch.object(MODULE, name, value)
            override.start()
            self.addCleanup(override.stop)

    def test_stage_preserves_source_and_refuses_overwriting_release(self):
        release = MODULE.stage(self.source, self.releases)
        self.assertEqual(self.holder.read_bytes(), self.original)
        self.assertEqual(
            (release / self.holder.name).read_text(), "#!/bin/bash\necho after\n"
        )
        self.assertTrue((release / "release.json").is_file())
        with self.assertRaises(FileExistsError):
            MODULE.stage(self.source, self.releases)
        self.assertEqual(list(self.releases.iterdir()), [release])

    def test_changed_source_fails_before_staging(self):
        self.holder.write_text("different installed version\n")
        with self.assertRaisesRegex(ValueError, "unsupported installed SMG source"):
            MODULE.stage(self.source, self.releases)
        self.assertEqual(list(self.releases.iterdir()), [])

    def test_patch_failure_publishes_no_release(self):
        self.patch.write_text(
            self.patch.read_text().replace("echo before", "echo wrong")
        )
        with self.assertRaises(MODULE.subprocess.CalledProcessError):
            MODULE.stage(self.source, self.releases)
        self.assertEqual(list(self.releases.iterdir()), [])
        self.assertEqual(self.holder.read_bytes(), self.original)


if __name__ == "__main__":
    unittest.main()
