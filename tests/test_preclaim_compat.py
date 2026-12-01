"""Opt-in Linux qualification of the independently deployed SMG holder.

Supply AMD_CI_TEST_PRECLAIM_SOURCE as a read-only deployment snapshot directory.
No production paths, systemd units, containers or GPUs are used.
"""

import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest


SOURCE = os.environ.get("AMD_CI_TEST_PRECLAIM_SOURCE")
BASE_SHA = "629c98f0967d28a6ec5d509c60822497099754531140cf2dc60638541588cd01"
PATCH = (
    Path(__file__).resolve().parents[1] / "shared/compat/smg-preclaim-quarantine.patch"
)


@unittest.skipUnless(SOURCE, "deployed preclaim snapshot not supplied")
class PreclaimCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        original = Path(SOURCE) / "amd-ci-hold-host-lease"
        self.assertEqual(hashlib.sha256(original.read_bytes()).hexdigest(), BASE_SHA)
        self.holder = self.root / original.name
        shutil.copyfile(original, self.holder)
        boundary = Path(SOURCE) / "linux_boundary.py"
        self.assertIn(
            hashlib.sha256(boundary.read_bytes()).hexdigest(),
            {"ded2ba0c3f71fba56d88259652e5c6b2b38a30bbf163d5ad37893563bedb5df0",
             "fb83a002ac4a9e52d902461f165cb07c393c536eb7d827430c7abdfa9531550f"},
        )
        shutil.copyfile(boundary, self.root / boundary.name)
        subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(PATCH)],
            cwd=self.root,
            check=True,
            capture_output=True,
        )
        self.lock = self.root / "host.lock"
        self.lock.touch()
        self.ready = self.root / "ready"
        self.owner = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.addCleanup(self.stop, self.owner)
        self.owner_start = (
            Path(f"/proc/{self.owner.pid}/stat")
            .read_text()
            .rsplit(") ", 1)[1]
            .split()[19]
        )
        self.claims = self.root / "host.lock.claims"
        self.claims.mkdir()
        # Only the recovery boundary is substituted. The holder executes its
        # original same-FD recovery branch, including the failure hold loop.
        (self.root / "lifecycle.py").write_text(
            "import fcntl, pathlib, sys\n"
            "p=pathlib.Path(__file__).parent\n"
            "with (p/'host.lock').open('a') as f:\n"
            " try: fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
            " except BlockingIOError: (p/'recovery-held').touch()\n"
            " else: sys.exit(99)\n"
            "sys.exit(1 if (p/'fail-recovery').exists() else 0)\n"
        )

    @staticmethod
    def stop(process):
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=3)

    def launch(self, recovery=False):
        args = ["bash", str(self.holder), "--lock-path", str(self.lock)]
        if recovery:
            args += ["--recovery-state", str(self.root / "state.json")]
        args += [str(self.owner.pid), self.owner_start, str(self.ready), "5"]
        process = subprocess.Popen(
            args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.addCleanup(self.stop, process)
        return process

    def wait_file(self, path):
        until = time.monotonic() + 6
        while not path.exists() and time.monotonic() < until:
            time.sleep(0.02)
        self.assertTrue(path.exists(), str(path))

    def assert_locked(self, expected):
        with self.lock.open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                self.assertTrue(expected)
            else:
                self.assertFalse(expected)

    def test_claim_created_while_waiting_blocks_admission_without_recovery(self):
        with self.lock.open("a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            holder = self.launch(recovery=True)
            self.wait_file(Path(str(self.ready) + ".holder-pid"))
            claim = self.claims / "renderD129.claim"
            claim.write_text("foreign-owner\n")
            fcntl.flock(stream, fcntl.LOCK_UN)
        self.wait_file(self.ready)
        self.assertEqual(self.ready.read_text().strip(), "quarantined")
        self.assertEqual(holder.wait(timeout=6), 1)
        self.assertEqual(claim.read_text(), "foreign-owner\n")
        self.assertFalse((self.root / "recovery-held").exists())
        self.assert_locked(False)

    def test_legacy_protocol_releases_after_owner_exit(self):
        holder = self.launch()
        self.wait_file(self.ready)
        self.assertEqual(self.ready.read_text().strip(), "acquired")
        self.assert_locked(True)
        self.stop(self.owner)
        self.assertEqual(holder.wait(timeout=6), 0)
        self.assert_locked(False)

    def test_recovery_keeps_same_lock_and_releases_only_on_success(self):
        holder = self.launch(recovery=True)
        self.wait_file(self.ready)
        self.assertEqual(self.ready.read_text().strip(), "acquired")
        self.stop(self.owner)
        self.assertEqual(holder.wait(timeout=6), 0)
        self.assertTrue((self.root / "recovery-held").exists())
        self.assert_locked(False)

    def test_failed_recovery_retains_lock(self):
        (self.root / "fail-recovery").touch()
        holder = self.launch(recovery=True)
        self.wait_file(self.ready)
        self.stop(self.owner)
        self.wait_file(self.root / "recovery-held")
        with self.assertRaises(subprocess.TimeoutExpired):
            holder.wait(timeout=0.5)
        self.assert_locked(True)

    def candidate_package(self):
        package = self.root / "package"
        package.mkdir()
        for name in ("lifecycle.py", "calendar_policy.py"):
            shutil.copyfile(Path(SOURCE) / name, package / name)
        shutil.copyfile(self.root / "linux_boundary.py", package / "linux_boundary.py")
        shutil.copyfile(self.holder, package / self.holder.name)
        return package

    def test_old_qualification_receipt_is_rejected(self):
        package = self.candidate_package()
        # Import the real deployed validator in an isolated process. Substitute
        # only receipt I/O, not the source hashes or the validation decision.
        code = r"""
import sys
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import lifecycle as life
old = life.source_hashes()
life.HERE = Path(sys.argv[2])
new = life.source_hashes()
assert {key for key in old if old[key] != new[key]} == {'amd-ci-hold-host-lease', 'linux_boundary.py'}
with patch.object(life, 'read_root_json', return_value={'source_hashes': old}):
    try:
        life.require_runtime_seams({'qualification_receipt': 'unused'})
    except life.Denied as exc:
        assert 'qualification receipt source mismatch' in str(exc), str(exc)
    else:
        raise AssertionError('old receipt was accepted')
"""
        result = subprocess.run(
            [sys.executable, "-c", code, str(Path(SOURCE).resolve()), str(package)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejected_holder_may_exit_before_identity_read(self):
        package = self.candidate_package()
        code = r"""
import json, os, stat, sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
sys.path.insert(0, sys.argv[1])
import lifecycle as life
import linux_boundary as boundary
root = Path(sys.argv[1])
config = {'active_state': str(root/'state.json'), 'owner_unit': 'test-owner.service',
          'qualification_receipt': str(root/'qualification.json'),
          'profile': 'pr', 'registration_id': 'test', '_config_sha256': 'test',
          'cleanup_seconds': 1, 'margin_seconds': 1, 'lease_wait_seconds': 1}
read_text = Path.read_text

def read(path, *args, **kwargs):
    if str(path) == f'/proc/{os.getpid()}/cgroup':
        return '0::/system.slice/test-owner.service\n'
    return read_text(path, *args, **kwargs)

def submit(args):
    ready = Path(args[-2])
    ready.write_text('quarantined\n')
    Path(str(ready)+'.holder-pid').write_text('999999999')

lock = SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=stat.S_IFREG,
                       st_uid=0, st_dev=1, st_ino=1))
with patch.object(life, 'trusted'), patch.object(life, 'LOCK', lock), \
     patch.object(life, 'write_state', side_effect=lambda p,s: p.write_text(json.dumps(s))), \
     patch.object(Path, 'read_text', read), patch.object(boundary, 'command', submit):
    try:
        boundary.LinuxBoundary(config).acquire(config)
    except life.Denied as exc:
        assert str(exc) == 'lease was not acquired: quarantined', str(exc)
    else:
        raise AssertionError('refused lease was admitted')
"""
        result = subprocess.run(
            [sys.executable, "-c", code, str(package)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
