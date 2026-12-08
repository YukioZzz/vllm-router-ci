"""Linux CPU integration: real processes/flock, synthetic VRAM and Docker CLI.

Two local subprocesses represent independent host lock domains. This tests the
admission protocol and rollback, not SSH connectivity or RDMA/GPU isolation.
"""

import copy
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SHARED = Path(__file__).resolve().parents[1] / "shared"
sys.path.insert(0, str(SHARED))
from gpu_lease import Pool, lock, start_time
from job_lease import Peer, commands as node_commands, rdma_pairs
from node_lease import rdma_slots
from rdma_environment import assignments


def eventually(predicate, seconds=6):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.03)
    raise AssertionError("condition did not become true")


class JobLeaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        docker = self.root / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n")
        docker.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(self.root) + ":" + os.environ["PATH"],
            PYTHONPATH=str(SHARED),
        )
        self.configs = []
        for host in range(2):
            config = {
                "host_lock": str(self.root / f"host{host}.lock"),
                "model_cache": "/models",
                "cpus_per_gpu": 2,
                "memory_bytes_per_gpu": 4 * 1024**3,
                "max_lease_seconds": 10,
                "drain_seconds": 1,
                "gpus": [],
                "rdma_slots": [
                    {
                        "nic": "mlx5_0",
                        "uverbs": "/dev/infiniband/uverbs0",
                        "interface": "eth2",
                        "address": f"192.168.200.{host + 1}",
                        "port_base": 15000,
                    }
                ],
            }
            for index in range(2):
                vram = self.root / f"vram-{host}-{index}"
                vram.write_text("0")
                config["gpus"].append(
                    {
                        "device": f"/dev/dri/renderD{128 + index}",
                        "vram_path": str(vram),
                        "idle_bytes": 10,
                    }
                )
            Path(config["host_lock"]).touch()
            Path(config["host_lock"] + ".gate").touch()
            self.configs.append(config)

    def node_command(self, host, count=1, seconds=None):
        config = copy.deepcopy(self.configs[host])
        if seconds:
            config["max_lease_seconds"] = seconds
        # Only the test's config construction bypasses root-owned inventory.
        return [
            sys.executable,
            "-c",
            (
                "import json,sys; from gpu_lease import Pool; import node_lease; "
                "node_lease.host_identity=lambda:sys.argv[3]; "
                "nic=sys.argv[-1] if sys.argv[-1].startswith('mlx5_') else None; "
                "sys.exit(node_lease.serve(Pool(json.loads(sys.argv[1])),int(sys.argv[2]),True,nic=nic))"
            ),
            json.dumps(config),
            str(count),
            f"{host + 1:032x}",
        ]

    def peer(self, host=0, **kwargs):
        command = [
            "env",
            "PATH=" + self.env["PATH"],
            "PYTHONPATH=" + str(SHARED),
            *self.node_command(host, **kwargs),
        ]
        peer = Peer(command)
        self.addCleanup(
            lambda: peer.close(False, 3) if peer.process.poll() is None else None
        )
        return peer

    def claims(self, host):
        return list(Path(self.configs[host]["host_lock"] + ".claims").glob("*.claim"))

    def coordinator(
        self,
        count=1,
        commands=None,
        owner_command=None,
        lease_seconds=8,
        pairs=None,
        name="ready",
    ):
        owner = subprocess.Popen(owner_command or ["sleep", "30"])
        self.addCleanup(
            lambda: (owner.terminate(), owner.wait()) if owner.poll() is None else None
        )
        ready = self.root / f"{name}.json"
        if name != "ready":
            directory = self.root / name
            directory.mkdir()
            ready = directory / "ready.json"
        config = {
            "worker_ssh_host": "test-worker",
            "max_lease_seconds": lease_seconds,
            "drain_seconds": 1,
            "rdma_pairs": pairs or [["mlx5_0", "mlx5_0"]],
        }
        if commands is None:
            commands = [self.node_command(host, count) for host in range(2)]
        program = (
            "import json,sys; from job_lease import supervise; "
            "sys.exit(supervise(json.loads(sys.argv[1]),int(sys.argv[2]),"
            "(int(sys.argv[3]),sys.argv[4]),sys.argv[5],wait_seconds=5,"
            "peer_commands=lambda pair:[cmd+[nic] for cmd,nic in zip(json.loads(sys.argv[6]),pair)]))"
        )
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                program,
                json.dumps(config),
                str(count),
                str(owner.pid),
                start_time(owner.pid),
                str(ready),
                json.dumps(commands),
            ],
            env=self.env,
        )
        self.addCleanup(
            lambda: (
                (proc.terminate(), proc.wait(timeout=15))
                if proc.poll() is None
                else None
            )
        )
        return owner, proc, ready

    def test_link_pairs_are_explicit_and_names_need_not_match(self):
        config = {
            "worker_ssh_host": "test-worker",
            "rdma_pairs": [["mlx5_0", "mlx5_7"]],
        }
        pair = rdma_pairs(config)[0]
        local, remote = node_commands(config, 1, pair)
        self.assertEqual(local[-2:], ["--rdma-nic", "mlx5_0"])
        self.assertTrue(remote[-1].endswith("--rdma-nic mlx5_7"))
        for value in (None, [], [["mlx5_0"]], [["mlx5_0", "eth2"]], [pair, pair]):
            with self.subTest(value=value), self.assertRaises(ValueError):
                rdma_pairs(dict(config, rdma_pairs=value))

    def test_concurrent_jobs_preserve_qualified_pairs(self):
        for host in range(2):
            self.configs[host]["rdma_slots"].append(
                {
                    "nic": "mlx5_1",
                    "uverbs": "/dev/infiniband/uverbs1",
                    "interface": "eth3",
                    "address": f"192.168.201.{host + 1}",
                    "port_base": 16000,
                }
            )
        # Deliberately different names at the ends of each qualified link.
        pairs = [["mlx5_0", "mlx5_1"], ["mlx5_1", "mlx5_0"]]
        jobs = [self.coordinator(pairs=pairs, name=f"job{i}") for i in range(2)]
        manifests = []
        observed = []
        for owner, proc, ready in jobs:
            eventually(ready.exists)
            manifest = Path(json.loads(ready.read_text())["job_lease"])
            manifests.append(manifest)
            job = json.loads(manifest.read_text())
            observed.append([n["grant"]["rdma"]["nic"] for n in job["nodes"]])
        self.assertCountEqual(observed, pairs)
        for index, (owner, proc, ready) in enumerate(jobs):
            manifests[index].with_suffix(".finished").touch()
            owner.terminate()
            owner.wait()
            self.assertEqual(proc.wait(timeout=5), 0)
            if index == 0:
                self.assertEqual(len(self.claims(0)), 2)
                self.assertEqual(len(self.claims(1)), 2)
        self.assertFalse(self.claims(0) + self.claims(1))

    def test_prepared_abort_releases_but_active_eof_quarantines(self):
        for active in (False, True):
            peer = self.peer()
            self.assertEqual(peer.read()["status"], "prepared")
            if active:
                peer.send({"action": "activate"})
                self.assertEqual(peer.read(), {"status": "active"})
            peer.process.stdin.close()
            self.assertEqual(peer.process.wait(timeout=3), int(active))
            self.assertEqual(bool(self.claims(0)), active)
            peer.close(False, 3)

    def test_same_host_and_short_node_budget_fail_before_publication(self):
        for fault in ("same_host", "short_budget"):
            commands = [self.node_command(host) for host in range(2)]
            if fault == "same_host":
                commands[1][-1] = commands[0][-1]
            else:
                commands[1] = self.node_command(1, seconds=5)
            with self.subTest(fault=fault):
                owner, proc, ready = self.coordinator(commands=commands)
                self.assertNotEqual(proc.wait(timeout=5), 0)
                self.assertFalse(ready.exists())
                self.assertFalse(self.claims(0) + self.claims(1))
                owner.terminate()
                owner.wait()

    def test_fragmented_protocol_is_bounded(self):
        peer = self.peer(seconds=1)
        peer.read()
        peer.process.stdin.write(b'{"action":')
        peer.process.stdin.flush()
        self.assertEqual(peer.process.wait(timeout=3), 0)
        self.assertFalse(self.claims(0))
        peer.close(False, 3)

    def test_pair_success_consumes_counts_and_scoped_rdma_resources(self):
        owner, proc, ready = self.coordinator(count=2)
        eventually(ready.exists)
        manifest = Path(json.loads(ready.read_text())["job_lease"])
        job = json.loads(manifest.read_text())
        for host in range(2):
            self.assertEqual(len(job["nodes"][host]["grant"]["devices"]), 2)
            self.assertIsNone(lock(self.configs[host]["host_lock"], fcntl.LOCK_EX))
        script = assignments(job, [n["grant"] for n in job["nodes"]])
        self.assertIn("P_GPU_COUNT=2", script)
        metrics_port = job["nodes"][0]["grant"]["rdma"]["port_base"] + 5
        self.assertIn(f"ROUTER_METRICS_PORT={metrics_port}", script)
        self.assertIn("--device=/dev/infiniband/uverbs0", script)
        self.assertNotIn("--privileged", script)
        self.assertNotIn("--ipc=host", script)
        self.assertIn("HIP_VISIBLE_DEVICES=0,1", script)
        manifest.with_suffix(".finished").touch()
        owner.terminate()
        owner.wait()
        self.assertEqual(proc.wait(timeout=5), 0)
        self.assertFalse(self.claims(0) + self.claims(1))

    def test_busy_second_host_releases_first_before_retry(self):
        busy = Pool(self.configs[1]).acquire(2)
        self.addCleanup(lambda: busy.release(True) if busy.descriptors else None)
        commands = [self.node_command(host) for host in range(2)]
        marker = self.root / "second-host-contacted"
        commands[1][2] = commands[1][2].replace(
            "sys.exit(",
            "from pathlib import Path; Path(sys.argv[4]).touch(); sys.exit(",
        )
        commands[1].append(str(marker))
        owner, proc, ready = self.coordinator(commands=commands)
        eventually(marker.exists)
        # Wait by acquiring, not by observing a momentary absence of claims;
        # a new attempt can start between a directory read and flock.
        first = None

        def acquire_first():
            nonlocal first
            first = Pool(self.configs[0]).acquire(2)
            return first is not None

        eventually(acquire_first)
        self.addCleanup(lambda: first.release(True) if first.descriptors else None)
        self.assertFalse(ready.exists())
        first.release(True)
        busy.release(True)
        eventually(ready.exists)
        manifest = Path(json.loads(ready.read_text())["job_lease"])
        manifest.with_suffix(".finished").touch()
        owner.terminate()
        owner.wait()
        self.assertEqual(proc.wait(timeout=5), 0)

    def test_timeout_collects_late_receipt_before_releasing_both_nodes(self):
        ready = self.root / "ready.json"
        code = (
            "import signal,time,json,sys; from pathlib import Path; "
            "ready=Path(sys.argv[1]); "
            "signal.signal(signal.SIGTERM, lambda *_: "
            "(time.sleep(1), Path(json.loads(ready.read_text())['job_lease']).with_suffix('.finished').touch(), sys.exit(0))); "
            "time.sleep(30)"
        )
        # Equal node/job budgets exercise node shutdown headroom as well.
        commands = [self.node_command(host, seconds=1) for host in range(2)]
        for command in commands:
            command[2] = command[2].replace(
                "node_lease.host_identity=",
                "node_lease.OWNER_GRACE_SECONDS=0; node_lease.host_identity=",
            )
        # A slow first cleanup must not delay sending release to the second node.
        commands[0][2] = commands[0][2].replace(
            "sys.exit(",
            "import time; cleanup=node_lease.cleanup_resources; node_lease.cleanup_resources=lambda lease:(time.sleep(6),cleanup(lease)); sys.exit(",
        )
        owner, proc, ready = self.coordinator(
            commands=commands,
            owner_command=[sys.executable, "-c", code, str(ready)],
            lease_seconds=1,
        )
        self.assertEqual(proc.wait(timeout=12), 124)
        owner.wait(timeout=2)
        self.assertFalse(self.claims(0) + self.claims(1))

    def test_busy_backoff_reduces_attempts_and_remains_cancellable(self):
        busy = Pool(self.configs[1]).acquire(2)
        self.addCleanup(lambda: busy.release(True) if busy.descriptors else None)
        attempts = self.root / "attempts"
        commands = [self.node_command(host) for host in range(2)]
        commands[1][2] = commands[1][2].replace(
            "sys.exit(",
            "from pathlib import Path; f=open(sys.argv[4],'a'); f.write('attempt\\n'); f.close(); sys.exit(",
        )
        commands[1].append(str(attempts))
        owner, proc, ready = self.coordinator(commands=commands)
        eventually(attempts.exists)
        time.sleep(3.5)
        self.assertLessEqual(len(attempts.read_text().splitlines()), 3)
        self.assertFalse(self.claims(0))
        proc.terminate()
        self.assertEqual(proc.wait(timeout=2), 130)
        self.assertTrue(busy.path.exists())
        self.assertFalse(ready.exists())

    def test_remote_holder_death_stops_job_and_retains_both_claims(self):
        owner, proc, ready = self.coordinator()
        eventually(ready.exists)
        manifest = Path(json.loads(ready.read_text())["job_lease"])
        job = json.loads(manifest.read_text())
        os.kill(job["nodes"][1]["grant"]["owner_pid"], signal.SIGKILL)
        self.assertNotEqual(proc.wait(timeout=5), 0)
        owner.wait(timeout=2)
        self.assertTrue(self.claims(0))
        self.assertTrue(self.claims(1))

    def test_failed_docker_cleanup_does_not_release_claims_or_report_success(self):
        owner, proc, ready = self.coordinator()
        eventually(ready.exists)
        manifest = Path(json.loads(ready.read_text())["job_lease"])
        (self.root / "docker").write_text("#!/bin/sh\nexit 42\n")
        manifest.with_suffix(".finished").touch()
        owner.terminate()
        owner.wait()
        self.assertNotEqual(proc.wait(timeout=5), 0)
        self.assertTrue(self.claims(0) and self.claims(1))

    def test_multiple_rdma_jobs_get_distinct_nics_ports_and_gpus(self):
        self.configs[0]["rdma_slots"].append(
            {
                "nic": "mlx5_1",
                "uverbs": "/dev/infiniband/uverbs1",
                "interface": "eth3",
                "address": "192.168.201.1",
                "port_base": 16000,
            }
        )
        first = self.peer()
        a = first.read()["grant"]
        second = self.peer()
        b = second.read()["grant"]
        self.assertNotEqual(a["devices"], b["devices"])
        self.assertNotEqual(a["rdma"]["uverbs"], b["rdma"]["uverbs"])
        self.assertNotEqual(a["rdma"]["port_base"], b["rdma"]["port_base"])
        self.assertTrue(first.close(True, 3))
        self.assertTrue(second.close(True, 3))

    def test_duplicate_nic_device_and_overlapping_ports_rejected(self):
        for field, value in (
            ("nic", "mlx5_0"),
            ("uverbs", "/dev/infiniband/uverbs0"),
            ("port_base", 15010),
        ):
            config = copy.deepcopy(self.configs[0])
            second = {
                "nic": "mlx5_1",
                "uverbs": "/dev/infiniband/uverbs1",
                "interface": "eth3",
                "address": "192.168.201.1",
                "port_base": 16000,
            }
            second[field] = value
            config["rdma_slots"].append(second)
            with self.subTest(field=field), self.assertRaises(ValueError):
                rdma_slots(config)


if __name__ == "__main__":
    unittest.main()
