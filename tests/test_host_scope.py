"""Linux CPU tests: real process lifetimes and flock, mocked host hardware/SSH.

Only temporary copies have their fixed installation paths redirected.
"""

import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


class HostScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        for name in ("local.lock", "remote.lock"):
            (self.directory / name).touch()
            (self.directory / (name + ".gate")).touch()
        self.log = self.directory / "calls"
        self.env = {**os.environ, "PATH": f"{self.directory}:{os.environ['PATH']}"}
        self.script("ssh", f"echo ssh >> {self.log}; exit 99")

    def script(self, name, body):
        path = self.directory / name
        path.write_text("#!/bin/bash\nset -e\n" + body + "\n")
        path.chmod(0o755)
        return path

    def copy(self, name, replacements=()):
        source = (ROOT / "buildkite" / name).read_text()
        for old, new in replacements:
            assert old in source, old
            source = source.replace(old, str(new))
        return self.script(name, source)

    def run_script(self, path, *args):
        return subprocess.run(
            [str(path), *args], env=self.env, capture_output=True, text=True, timeout=10
        )

    def process(self, args):
        process = subprocess.Popen(
            args, env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

        def stop():
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)

        self.addCleanup(stop)
        return process

    def wait_for(self, predicate):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("condition timed out")

    def free(self, path):
        return subprocess.run(["flock", "-n", str(path), "true"]).returncode == 0

    def holder(self, scope):
        owner = self.process(["sleep", "60"])
        start = (
            Path(f"/proc/{owner.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
        )
        local = self.directory / "local.lock"
        ready = self.directory / "ready"
        path = self.copy(
            "hold-cluster-lease.sh",
            [
                ("/run/lock/amd-ci-gpu.lock", local),
                ("RETRY_SECONDS=10", "RETRY_SECONDS=0.1"),
            ],
        )
        holder = self.process([str(path), str(owner.pid), start, str(ready), *scope])
        return owner, holder, local, ready

    def test_single_never_contacts_worker_and_releases_on_owner_exit(self):
        owner, holder, local, ready = self.holder(["1"])
        self.wait_for(lambda: ready.exists())
        self.assertEqual(ready.read_text().strip(), "acquired")
        self.assertFalse(self.free(local))
        self.assertFalse(self.log.exists())
        owner.terminate()
        owner.wait()
        self.assertEqual(holder.wait(timeout=5), 0)
        self.assertTrue(self.free(local))

    def test_pair_default_holds_both_and_releases_on_owner_exit(self):
        remote = self.directory / "remote.lock"
        self.script(
            "ssh", f"exec bash {ROOT}/shared/hold-remote-lease.sh --lock-path {remote}"
        )
        owner, holder, local, ready = self.holder([])
        self.wait_for(lambda: ready.exists())
        self.assertEqual(ready.read_text().strip(), "acquired")
        self.assertFalse(self.free(local))
        self.assertFalse(self.free(remote))
        owner.terminate()
        owner.wait()
        self.assertEqual(holder.wait(timeout=5), 0)
        self.wait_for(lambda: self.free(remote))
        self.assertTrue(self.free(local))

    def test_lost_worker_lease_terminates_pair_owner(self):
        self.script("ssh", "echo acquired; sleep 0.2")
        owner, holder, local, ready = self.holder(["2"])
        self.assertEqual(holder.wait(timeout=5), 1)
        owner.wait(timeout=5)
        self.assertEqual(ready.read_text().strip(), "lease-lost")
        self.assertTrue(self.free(local))

    def test_busy_worker_does_not_retain_local_lock(self):
        self.script("ssh", f"echo contacted >> {self.log}; echo busy; exit 75")
        _, holder, local, ready = self.holder(["2"])
        self.wait_for(self.log.exists)
        self.wait_for(lambda: self.free(local))
        self.assertFalse(ready.exists())
        self.assertIsNone(holder.poll())

    def test_worker_failure_releases_gate_and_host_during_retry(self):
        for response in ("exit 99", "echo unexpected; exit 0"):
            with self.subTest(response=response):
                self.log.unlink(missing_ok=True)
                self.script("ssh", f"echo contacted >> {self.log}; {response}")
                owner, holder, local, ready = self.holder(["2"])
                self.wait_for(self.log.exists)
                self.wait_for(
                    lambda: subprocess.run(
                        [
                            "flock",
                            "-sn",
                            str(local) + ".gate",
                            "flock",
                            "-sn",
                            str(local),
                            "true",
                        ],
                    ).returncode
                    == 0
                )
                self.assertFalse(ready.exists())
                self.assertIsNone(holder.poll())
                holder.terminate()
                holder.wait(timeout=5)
                owner.terminate()
                owner.wait(timeout=5)

    def test_missing_gate_fails_before_contacting_worker(self):
        gate = self.directory / "local.lock.gate"
        gate.unlink()
        _, holder, _, ready = self.holder(["2"])
        self.assertNotEqual(holder.wait(timeout=5), 0)
        self.assertFalse(gate.exists())
        self.assertEqual(ready.read_text().strip(), "lock-unavailable")
        self.assertFalse(self.log.exists())
        acquire = self.copy(
            "acquire-cluster-lease.sh",
            [
                (
                    "/usr/local/sbin/vllm-router-rocm-hold-cluster-lease",
                    self.directory / "hold-cluster-lease.sh",
                )
            ],
        )
        bootstrap = self.script("buildkite-agent", f'"{acquire}" 2')
        result = self.run_script(bootstrap, "bootstrap")
        self.assertEqual(result.returncode, 1)
        self.assertIn("check tmpfiles provisioning", result.stderr)
        self.assertFalse(self.log.exists())

    def test_quarantine_blocks_both_scopes(self):
        claims = self.directory / "local.lock.claims"
        claims.mkdir()
        (claims / "renderD128.claim").touch()
        for args in ([], ["1"], ["2"]):
            with self.subTest(args=args):
                owner, holder, local, ready = self.holder(args)
                self.assertEqual(holder.wait(timeout=5), 1)
                self.assertEqual(ready.read_text().strip(), "quarantined")
                self.assertFalse(self.log.exists())
                self.assertTrue(self.free(local))
                owner.terminate()
                owner.wait(timeout=5)

    def test_invalid_scope_rejected(self):
        for name in (
            "acquire-cluster-lease.sh",
            "wait-for-cluster.sh",
            "preflight.sh",
            "ensure-pinned-image.sh",
        ):
            with self.subTest(name=name):
                for value in ("", "single", "pair", "0", "3"):
                    self.assertEqual(
                        self.run_script(self.copy(name), value).returncode, 2
                    )
        _, holder, _, ready = self.holder(["invalid"])
        self.assertEqual(holder.wait(timeout=5), 2)
        self.assertFalse(ready.exists())

    def test_hook_and_readiness_forward_scope(self):
        acquire = self.script("acquire", f'echo "acquire:$1" >> {self.log}')
        ensure = self.script("ensure", f'echo "ensure:$1" >> {self.log}')
        preflight = self.script("preflight", f'echo "preflight:$1" >> {self.log}')
        wait = self.copy(
            "wait-for-cluster.sh",
            [
                ("/usr/local/sbin/vllm-router-rocm-ensure-image", ensure),
                ("/usr/local/sbin/vllm-router-rocm-preflight", preflight),
            ],
        )
        hook = self.copy(
            "pre-command",
            [
                ("/usr/local/sbin/vllm-router-rocm-acquire-cluster-lease", acquire),
                ("/usr/local/sbin/vllm-router-rocm-wait-ready", wait),
            ],
        )
        for scope in (None, "1", "2"):
            if scope is None:
                self.env.pop("AMD_CI_NODES", None)
            else:
                self.env["AMD_CI_NODES"] = scope
            self.assertEqual(self.run_script(hook).returncode, 0)
        self.assertEqual(
            self.log.read_text().splitlines(),
            [
                f"{phase}:{scope}"
                for scope in ("2", "1", "2")
                for phase in ("acquire", "ensure", "preflight")
            ],
        )

    def test_failed_acquisition_does_not_run_readiness(self):
        acquire = self.script("acquire", "exit 75")
        readiness = self.script("readiness", f"echo unexpected >> {self.log}")
        hook = self.copy(
            "pre-command",
            [
                ("/usr/local/sbin/vllm-router-rocm-acquire-cluster-lease", acquire),
                ("/usr/local/sbin/vllm-router-rocm-wait-ready", readiness),
            ],
        )
        self.env["AMD_CI_NODES"] = "1"
        self.assertEqual(self.run_script(hook).returncode, 75)
        self.assertFalse(self.log.exists())

    def test_single_image_check_never_contacts_worker(self):
        self.script("docker", f"echo docker >> {self.log}")
        path = self.copy(
            "ensure-pinned-image.sh",
            [
                (
                    "/var/lib/buildkite-agent/.vllm-router-rocm-image.lock",
                    self.directory / "image.lock",
                )
            ],
        )
        self.assertEqual(self.run_script(path, "1").returncode, 0)
        self.assertNotIn("ssh", self.log.read_text())

    def test_single_preflight_requires_local_gpu_but_not_worker_or_rdma(self):
        kernel = "6.8.0-134-generic"
        self.script("uname", f"echo {kernel}")
        self.script("dpkg-query", "printf 'ii '")
        self.script("dkms", f"echo 'amdgpu/1, {kernel}, x86_64: installed'")
        self.script("docker", "true")
        self.script(
            "rocm-smi",
            "if [[ $1 == -l ]]; then printf 'GPU[%s]\\n' {0..7}; else echo card0,0; fi",
        )
        boot = self.directory / "boot"
        boot.touch()
        grub = self.directory / "grub"
        grub.write_text(
            f'GRUB_DEFAULT="gnulinux-advanced-test>gnulinux-{kernel}-advanced-test"\n'
        )
        modules = self.directory / "modules"
        modules.write_text("amdgpu 0 0\n")
        (self.directory / "hub/models--Qwen--Qwen3-0.6B").mkdir(parents=True)
        path = self.copy(
            "preflight.sh",
            [
                ("/boot/vmlinuz-${EXPECTED_KERNEL}", boot),
                ("/etc/default/grub.d/99-vllm-router-kernel.cfg", grub),
                ("/proc/modules", modules),
                ("/var/lib/buildkite-agent/.cache/huggingface", self.directory),
                ("/var/lib/buildkite-agent/builds", self.directory),
                ("/var/lib/buildkite-agent/plugins", self.directory),
            ],
        )
        result = self.run_script(path, "1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.log.exists())
        self.script(
            "rocm-smi",
            "if [[ $1 == -l ]]; then printf 'GPU[%s]\\n' {0..7}; else echo card0,90; fi",
        )
        self.assertNotEqual(self.run_script(path, "1").returncode, 0)


if __name__ == "__main__":
    unittest.main()
