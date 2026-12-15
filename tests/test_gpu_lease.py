"""CPU tests use real Linux flock/proc/processes and temporary fake telemetry."""

import copy
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch, call
from datetime import datetime, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from gpu_lease import (
    Pool,
    cleanup_resources,
    fits_router_window,
    load_grant,
    lock,
    start_time,
)
from container_policy import buildkite_env, github_input

# Optional operator qualification against a snapshot of the deployed holder.
# It must support --lock-path; all probes use temporary locks and fake telemetry.
EXCLUSIVE_HOLDER = Path(
    os.environ.get(
        "AMD_CI_TEST_EXCLUSIVE_HOLDER",
        str(Path(__file__).resolve().parents[1] / "shared/hold-host-lease.sh"),
    )
).resolve()


class LeaseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = {
            "host_lock": str(self.root / "host.lock"),
            "model_cache": "/models",
            "cpus_per_gpu": 2,
            "memory_bytes_per_gpu": 1024**3,
            "max_lease_seconds": 5,
            "drain_seconds": 1,
            "gpus": [],
        }
        for n in range(4):
            telemetry = self.root / f"vram{n}"
            telemetry.write_text("0")
            self.config["gpus"].append(
                {
                    "device": f"/dev/dri/renderD{128 + n}",
                    "vram_path": str(telemetry),
                    "idle_bytes": 10,
                }
            )
        Path(self.config["host_lock"]).touch()
        Path(self.config["host_lock"] + ".gate").touch()
        self.pool = Pool(self.config)

    def acquire(self, count):
        lease = self.pool.acquire(count)
        self.assertIsNotNone(lease)
        self.addCleanup(lambda: lease.release(True) if lease.descriptors else None)
        return lease

    def test_actions_exclusive_respects_host_claims_and_all_devices(self):
        reader = self.acquire(1)
        self.assertIsNone(self.pool.acquire_exclusive())
        reader.release(True)
        retained = self.pool.state / "mlx5_0.claim"
        retained.write_text("quarantine")
        with self.assertRaisesRegex(RuntimeError, "retained claims"):
            self.pool.acquire_exclusive()
        self.assertEqual(retained.read_text(), "quarantine")
        retained.unlink()
        vram = Path(self.config["gpus"][0]["vram_path"])
        vram.write_text("11")
        with self.assertRaisesRegex(RuntimeError, "busy GPU memory"):
            self.pool.acquire_exclusive()
        vram.write_text("0")
        writer = self.pool.acquire_exclusive()
        try:
            self.assertTrue(writer.grant["exclusive"])
            self.assertEqual(len(writer.grant["devices"]), 4)
            self.assertIsNone(self.pool.acquire(1))
            self.assertIsNone(lock(self.config["host_lock"], fcntl.LOCK_SH))
        finally:
            writer.release(True)
        self.acquire(4)

    def test_mixed_runner_respects_sunday_pd_window(self):
        sunday = datetime(2026, 12, 13, 7, tzinfo=timezone.utc)
        self.assertTrue(fits_router_window(sunday, 3600))
        self.assertFalse(fits_router_window(sunday, 3600, mixed=True))
        self.assertTrue(
            fits_router_window(sunday.replace(hour=22, minute=35), 3600, mixed=True)
        )

    def test_two_clients_get_disjoint_gpus_and_legacy_waits(self):
        first, second = self.acquire(1), self.acquire(2)
        self.assertFalse(set(first.grant["devices"]) & set(second.grant["devices"]))
        self.assertEqual(second.grant["cpus"], 4)
        self.assertIsNone(lock(self.config["host_lock"], fcntl.LOCK_EX))
        self.assertIsNone(self.pool.acquire(2))
        first.release(True)
        second.release(True)
        fd = lock(self.config["host_lock"], fcntl.LOCK_EX)
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_missing_gate_fails_without_creating_it(self):
        gate = Path(self.config["host_lock"] + ".gate")
        gate.unlink()
        with self.assertRaises(FileNotFoundError):
            self.pool.acquire(1)
        repo = Path(__file__).resolve().parents[1]
        for name, args in (
            (
                "hold-host-lease.sh",
                [
                    str(os.getpid()),
                    start_time(os.getpid()),
                    str(self.root / "ready"),
                    "0",
                ],
            ),
            ("hold-remote-lease.sh", []),
        ):
            with self.subTest(holder=name):
                result = subprocess.run(
                    [
                        "bash",
                        str(repo / "shared" / name),
                        "--lock-path",
                        self.config["host_lock"],
                        *args,
                    ],
                    capture_output=True,
                    timeout=5,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(str(gate).encode(), result.stderr)
                self.assertFalse(gate.exists())
        self.assertFalse(list(self.pool.state.glob("*.claim")))

    def test_legacy_excludes_all_shared_clients(self):
        fd = lock(self.config["host_lock"], fcntl.LOCK_EX)
        try:
            self.assertIsNone(self.pool.acquire(1))
        finally:
            os.close(fd)
        self.acquire(4)

    def test_exclusive_holder_and_shared_pool_exclude_each_other(self):
        script = EXCLUSIVE_HOLDER
        ready = self.root / "smg.ready"
        args = [
            "bash",
            str(script),
            "--lock-path",
            self.config["host_lock"],
            str(os.getpid()),
            start_time(os.getpid()),
            str(ready),
            "0",
        ]
        holder = subprocess.Popen(args)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready.exists())
            self.assertEqual(ready.read_text().strip(), "acquired")
            self.assertIsNone(self.pool.acquire(1))
        finally:
            holder.terminate()
            holder.wait(timeout=5)
        # The shell's current sleep may retain its inherited flock briefly.
        deadline = time.monotonic() + 5
        fd = None
        while fd is None and time.monotonic() < deadline:
            fd = lock(self.config["host_lock"], fcntl.LOCK_EX)
            if fd is None:
                time.sleep(0.05)
        self.assertIsNotNone(fd)
        os.close(fd)
        ready.unlink()
        shared = self.acquire(1)
        result = subprocess.run(args, timeout=5)
        self.assertEqual(result.returncode, 75)
        self.assertEqual(ready.read_text().strip(), "busy")
        shared.release(True)

    def test_partial_allocation_rollback(self):
        first = self.acquire(3)
        self.assertIsNone(self.pool.acquire(2))
        second = self.acquire(1)
        self.assertEqual(len(set(first.grant["devices"] + second.grant["devices"])), 4)

    def test_busy_and_missing_telemetry(self):
        Path(self.config["gpus"][0]["vram_path"]).write_text("999")
        lease = self.acquire(3)
        self.assertNotIn("/dev/dri/renderD128", lease.grant["devices"])
        lease.release(True)
        Path(self.config["gpus"][1]["vram_path"]).unlink()
        with self.assertRaises(OSError):
            self.pool.acquire(4)
        fd = lock(self.config["host_lock"], fcntl.LOCK_EX)
        self.assertIsNotNone(fd)
        os.close(fd)

    def test_quarantine_is_not_reclaimed_by_idle_memory(self):
        first = self.acquire(2)
        first.release(False)
        self.assertTrue(first.path.exists())
        second = self.acquire(2)
        self.assertFalse(set(first.grant["devices"]) & set(second.grant["devices"]))
        self.assertIsNone(self.pool.acquire(1))

    def test_invalid_requests_and_duplicate_inventory(self):
        for count in (0, -1, 5, True, "2"):
            with self.subTest(count=count), self.assertRaises(ValueError):
                self.pool.acquire(count)
        bad = copy.deepcopy(self.config)
        bad["gpus"].append(bad["gpus"][0])
        with self.assertRaises(ValueError):
            Pool(bad)

    def test_stale_owner_is_not_a_valid_grant(self):
        lease = self.acquire(1)
        grant = load_grant(lease.path)
        grant["owner_start"] = "wrong-starttime"
        lease.path.write_text(json.dumps(grant))
        with self.assertRaises(ValueError):
            load_grant(lease.path)

    def test_process_death_retains_claims(self):
        config = self.root / "pool.json"
        config.write_text(json.dumps(self.config))
        code = "from gpu_lease import Pool; import json,sys,time; p=Pool(json.load(open(sys.argv[1]))); l=p.acquire(2); print(l.path,flush=True); time.sleep(30)"
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(config)],
            env=dict(os.environ, PYTHONPATH=sys.path[0]),
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            path = Path(child.stdout.readline().strip())
            self.assertTrue(path.exists())
            child.kill()
            child.wait(timeout=5)
            self.assertIsNone(self.pool.acquire(3))
            self.acquire(2)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()
            child.stdout.close()

    def test_supervisor_cancellation_cleans_only_its_label(self):
        docker = self.root / "docker"
        log = self.root / "docker.log"
        docker.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {log}\nexit 0\n')
        docker.chmod(0o755)
        config = self.root / "pool.json"
        config.write_text(json.dumps(self.config))
        marker = self.root / "child.json"
        code = 'from gpu_lease import Pool,supervise; import json,sys; sys.exit(supervise(Pool(json.load(open(sys.argv[1]))),1,2,[sys.executable,"-c",sys.argv[3]],None,None))'
        child_code = f"import os,time,pathlib; pathlib.Path({str(marker)!r}).write_text(str(os.getpid())); time.sleep(30)"
        child = subprocess.Popen(
            [sys.executable, "-c", code, str(config), "unused", child_code],
            env=dict(
                os.environ,
                PYTHONPATH=sys.path[0],
                PATH=str(self.root) + ":" + os.environ["PATH"],
            ),
        )
        try:
            until = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < until:
                time.sleep(0.05)
            self.assertTrue(marker.exists())
            child.terminate()
            self.assertEqual(child.wait(timeout=12), 130)
            self.assertIsNone(start_time(int(marker.read_text())))
            self.assertRegex(
                log.read_text(), r"ps -aq --filter label=amd-ci-lease=[0-9a-f]{32}"
            )
            self.assertFalse(list(self.pool.state.glob("*.claim")))
            self.acquire(4)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()

    def test_idle_listener_does_not_acquire_gpus(self):
        repo = Path(__file__).resolve().parents[1]
        runner = self.root / "runner"
        (runner / "bin").mkdir(parents=True)
        listener = runner / "bin/Runner.Listener"
        listener.write_text("#!/bin/sh\nsleep 1\n")
        listener.chmod(0o755)
        hook = self.root / "hook.js"
        hook.touch()
        # If the entry tries pre-admission, fail rather than use any live pool.
        python = self.root / "python3"
        python.write_text("#!/bin/sh\nexit 97\n")
        python.chmod(0o755)
        env = {
            k: v for k, v in os.environ.items() if not k.startswith("ACTIONS_RUNNER_")
        }
        env.update(
            PATH=str(self.root) + ":" + os.environ["PATH"], AMD_CI_DOCKER_HOOK=str(hook)
        )
        result = subprocess.run(
            [
                "bash",
                str(repo / "github-actions/shared-gpu-runner.sh"),
                "1",
                str(runner),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(list(self.pool.state.glob("*.claim")))

    def test_exclusive_options_cannot_replace_lease_or_remount_socket(self):
        for opts in ("--label=amd-ci-lease=x", "-v /var/run/docker.sock:/sock"):
            container = {"image": "rocm", "createOptions": opts}
            message = {"command": "prepare_job", "args": {"container": container}}
            with self.assertRaisesRegex(ValueError, "reserved"):
                github_input(message, {"exclusive": True})

    def test_github_policy_scopes_devices_and_preserves_input(self):
        grant = self.acquire(2).grant
        message = {
            "command": "prepare_job",
            "args": {
                "jobContainer": {
                    "image": "rocm@sha256:example",
                    "createOptions": "",
                    "environmentVariables": {
                        "AMD_CI_GPU_COUNT": "2",
                        "AMD_CI_NODES": "1",
                        "HIP_VISIBLE_DEVICES": "7",
                    },
                    "systemMountVolumes": [
                        {
                            "sourceVolumePath": "/runner/_work",
                            "targetVolumePath": "/__w",
                        }
                    ],
                }
            },
        }
        transformed = github_input(message, grant)["args"]["container"]
        self.assertNotIn("HIP_VISIBLE_DEVICES", transformed["environmentVariables"])
        self.assertIn("--device=/dev/dri/renderD129", transformed["createOptions"])
        self.assertNotIn("--device=/dev/dri ", transformed["createOptions"])
        self.assertIn("--cpus=4", transformed["createOptions"])
        self.assertEqual(message["args"]["jobContainer"]["createOptions"], "")
        for key, value in (
            ("createOptions", "--privileged"),
            ("userMountVolumes", [{"sourceVolumePath": "/dev"}]),
            ("portMappings", {"80": "80"}),
        ):
            bad = copy.deepcopy(message)
            bad["args"]["jobContainer"][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                github_input(bad, grant)
        for nodes in (None, "", "0", "2"):
            bad = copy.deepcopy(message)
            env = bad["args"]["jobContainer"]["environmentVariables"]
            if nodes is None:
                env.pop("AMD_CI_NODES")
            else:
                env["AMD_CI_NODES"] = nodes
            with (
                self.subTest(nodes=nodes),
                self.assertRaisesRegex(ValueError, "resources.nodes=1"),
            ):
                github_input(bad, grant)
        bad = copy.deepcopy(message)
        bad["args"]["container"] = bad["args"]["jobContainer"]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            github_input(bad, grant)
        for source, target in (
            ("/var/run/docker.sock", "/__w/socket"),
            ("/other", "/var/run/docker.sock"),
            ("/other", "/__t/../dev"),
        ):
            bad = copy.deepcopy(message)
            bad["args"]["jobContainer"]["systemMountVolumes"] = [
                {"sourceVolumePath": source, "targetVolumePath": target}
            ]
            with (
                self.subTest(target=target),
                self.assertRaisesRegex(ValueError, "mount"),
            ):
                github_input(bad, grant)
        message["args"]["services"] = [{"image": "redis"}]
        with self.assertRaises(ValueError):
            github_input(message, grant)

    def test_buildkite_plugin_contract(self):
        grant = self.acquire(2).grant
        env = {"AMD_CI_GPU_COUNT": "2", "BUILDKITE_PLUGINS": '[{"docker#v5.14.0": {}}]'}
        result = buildkite_env(grant, env)
        self.assertEqual(result["BUILDKITE_PLUGIN_DOCKER_DEVICES_0"], "/dev/kfd")
        self.assertEqual(
            result["BUILDKITE_PLUGIN_DOCKER_DEVICES_2"], "/dev/dri/renderD129"
        )
        for name in (
            "DEVICES_0",
            "PRIVILEGED",
            "NETWORK",
            "IPC",
            "PUBLISH_0",
            "VOLUMES_0",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                buildkite_env(
                    grant,
                    {
                        **env,
                        "AMD_CI_GPU_COUNT": "2",
                        "BUILDKITE_PLUGIN_DOCKER_" + name: "/dev",
                    },
                )
        with self.assertRaises(ValueError):
            buildkite_env(grant, {**env, "AMD_CI_GPU_COUNT": "1"})
        # Plugin variables arrive after the agent hook; inspect job JSON too.
        for key, value in (
            ("devices", ["/dev/dri"]),
            ("privileged", True),
            ("memory", "200g"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                buildkite_env(
                    grant,
                    {
                        **env,
                        "BUILDKITE_PLUGINS": json.dumps(
                            [{"docker#v5.14.0": {key: value}}]
                        ),
                    },
                )

    def test_exclusive_holder_rejects_quarantine(self):
        lease = self.acquire(1)
        lease.release(False)
        ready = self.root / "ready"
        script = EXCLUSIVE_HOLDER
        holder = subprocess.Popen(
            [
                "bash",
                str(script),
                "--lock-path",
                self.config["host_lock"],
                str(os.getpid()),
                start_time(os.getpid()),
                str(ready),
                "0",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            deadline = time.monotonic() + 5
            while (
                not ready.exists()
                and holder.poll() is None
                and time.monotonic() < deadline
            ):
                time.sleep(0.05)
            self.assertTrue(ready.exists(), "holder did not report admission status")
            self.assertEqual(ready.read_text().strip(), "quarantined")
            self.assertEqual(holder.wait(timeout=5), 1)
        finally:
            if holder.poll() is None:
                holder.terminate()
            holder.communicate(timeout=5)

    def test_repository_remote_holder_rejects_quarantine(self):
        lease = self.acquire(1)
        lease.release(False)
        remote = Path(__file__).resolve().parents[1] / "shared/hold-remote-lease.sh"
        result = subprocess.run(
            ["bash", str(remote), "--lock-path", self.config["host_lock"]],
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.strip(), "quarantined")

    def test_cleanup_failure_quarantines(self):
        docker = self.root / "docker"
        docker.write_text("#!/bin/sh\nexit 1\n")
        docker.chmod(0o755)
        code = 'from gpu_lease import Pool,supervise; import json,sys; sys.exit(supervise(Pool(json.loads(sys.argv[1])),1,2,["true"],None,None))'
        result = subprocess.run(
            [sys.executable, "-c", code, json.dumps(self.config)],
            env=dict(
                os.environ,
                PYTHONPATH=sys.path[0],
                PATH=str(self.root) + ":" + os.environ["PATH"],
            ),
            timeout=8,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("quarantined", result.stderr)
        self.assertEqual(len(list(self.pool.state.glob("*.claim"))), 1)

    def test_cleanup_scopes_networks_to_the_lease(self):
        lease = self.acquire(1)
        with (
            patch(
                "gpu_lease.subprocess.check_output",
                side_effect=["owned-container\n", "owned-network\n"],
            ) as query,
            patch("gpu_lease.subprocess.run") as remove,
        ):
            cleanup_resources(lease)
        label = ("amd-ci-lease-" + lease.token).encode().hex()
        self.assertEqual(
            query.call_args_list,
            [
                call(
                    [
                        "docker",
                        "ps",
                        "-aq",
                        "--filter",
                        "label=amd-ci-lease=" + lease.token,
                    ],
                    text=True,
                    timeout=30,
                ),
                call(
                    ["docker", "network", "ls", "-q", "--filter", "label=" + label],
                    text=True,
                    timeout=30,
                ),
            ],
        )
        self.assertEqual(
            remove.call_args_list,
            [
                call(["docker", "rm", "-f", "owned-container"], check=True, timeout=60),
                call(
                    ["docker", "network", "rm", "owned-network"], check=True, timeout=30
                ),
            ],
        )

    def test_owner_exit_requires_completion_receipt(self):
        docker = self.root / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n")
        docker.chmod(0o755)
        code = 'from gpu_lease import Pool,supervise; import json,sys; sys.exit(supervise(Pool(json.loads(sys.argv[1])),1,2,None,(int(sys.argv[2]),sys.argv[3]),sys.argv[4],buildkite_job_id="12345678-1234-1234-1234-123456789012"))'
        for finished in (True, False):
            with self.subTest(finished=finished):
                owner = subprocess.Popen(["sleep", "20"])
                ready = self.root / ("ready-" + str(finished))
                holder = subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        code,
                        json.dumps(self.config),
                        str(owner.pid),
                        start_time(owner.pid),
                        str(ready),
                    ],
                    env=dict(
                        os.environ,
                        PYTHONPATH=sys.path[0],
                        PATH=str(self.root) + ":" + os.environ["PATH"],
                    ),
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    deadline = time.monotonic() + 4
                    while not ready.exists() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertTrue(ready.exists())
                    path = Path(json.loads(ready.read_text())["lease"])
                    self.assertEqual(
                        load_grant(path)["docker_label"],
                        "com.buildkite.job-id=12345678-1234-1234-1234-123456789012",
                    )
                    if finished:
                        path.with_suffix(".finished").touch()
                    owner.terminate()
                    owner.wait(timeout=3)
                    _, error = holder.communicate(timeout=5)
                    self.assertEqual(holder.returncode, 0 if finished else 1, error)
                    self.assertEqual(
                        len(list(self.pool.state.glob("*.claim"))), 0 if finished else 1
                    )
                finally:
                    for child in (owner, holder):
                        if child.poll() is None:
                            child.kill()
                            child.wait()
                    holder.stderr.close()

    def test_exclusive_waiter_blocks_shared_renewal_and_cancel_reopens_gate(self):
        for holder_kind in ("host", "cluster", "remote"):
            with self.subTest(holder=holder_kind):
                first = self.acquire(1)
                ready = self.root / "waiting.ready"
                ready.unlink(missing_ok=True)
                repo = Path(__file__).resolve().parents[1]
                if holder_kind == "cluster":
                    script = self.root / "cluster.sh"
                    script.write_text(
                        (repo / "buildkite/hold-cluster-lease.sh")
                        .read_text()
                        .replace("/run/lock/amd-ci-gpu.lock", self.config["host_lock"])
                        .replace("RETRY_SECONDS=10", "RETRY_SECONDS=0.1")
                    )
                    args = [
                        "bash",
                        str(script),
                        str(os.getpid()),
                        start_time(os.getpid()),
                        str(ready),
                        "1",
                    ]
                elif holder_kind == "remote":
                    args = [
                        "bash",
                        str(repo / "shared/hold-remote-lease.sh"),
                        "--wait",
                        "--lock-path",
                        self.config["host_lock"],
                    ]
                else:
                    args = [
                        "bash",
                        str(EXCLUSIVE_HOLDER),
                        "--lock-path",
                        self.config["host_lock"],
                        str(os.getpid()),
                        start_time(os.getpid()),
                        str(ready),
                        "10",
                    ]
                waiter = subprocess.Popen(
                    args, stdin=subprocess.PIPE, stdout=subprocess.PIPE
                )
                try:
                    until = time.monotonic() + 3
                    while time.monotonic() < until:
                        probe = lock(self.config["host_lock"] + ".gate", fcntl.LOCK_SH)
                        if probe is None:
                            break
                        os.close(probe)
                        time.sleep(0.02)
                    else:
                        self.fail("exclusive waiter did not close admission gate")
                    # Spare GPUs cannot let a restarted listener bypass the waiter.
                    self.assertIsNone(self.pool.acquire(1))
                    if holder_kind == "remote":
                        waiter.stdin.close()  # lost coordinator while waiting
                    else:
                        first.release(True)
                        until = time.monotonic() + 3
                        while not ready.exists() and time.monotonic() < until:
                            time.sleep(0.02)
                        self.assertTrue(ready.exists())
                        self.assertEqual(ready.read_text().strip(), "acquired")
                        self.assertIsNone(self.pool.acquire(1))
                        waiter.terminate()
                    waiter.wait(timeout=3)
                    until = time.monotonic() + 3
                    renewal = None
                    while renewal is None and time.monotonic() < until:
                        renewal = self.pool.acquire(1)
                        time.sleep(0.02)
                    self.assertIsNotNone(renewal)
                    self.assertEqual(first.path.exists(), holder_kind == "remote")
                    renewal.release(True)
                finally:
                    if waiter.poll() is None:
                        waiter.kill()
                        waiter.wait()
                    waiter.stdout.close()
                    waiter.stdin.close()
                    if first.descriptors:
                        first.release(True)

    def test_timeout_accepts_receipt_written_during_owner_shutdown(self):
        docker = self.root / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n")
        docker.chmod(0o755)
        ready = self.root / "timeout-ready"
        armed = self.root / "armed"
        owner_code = (
            "import signal,time,json,sys; from pathlib import Path; "
            "ready=Path(sys.argv[1]); "
            "signal.signal(signal.SIGTERM, lambda *_: "
            "(time.sleep(1), Path(json.loads(ready.read_text())['lease']).with_suffix('.finished').touch(), sys.exit(0))); "
            "Path(sys.argv[2]).touch(); time.sleep(30)"
        )
        owner = subprocess.Popen(
            [sys.executable, "-c", owner_code, str(ready), str(armed)]
        )
        holder = None
        try:
            until = time.monotonic() + 3
            while not armed.exists() and time.monotonic() < until:
                time.sleep(0.02)
            self.assertTrue(armed.exists())
            config = dict(self.config, max_lease_seconds=1)
            code = "from gpu_lease import *; import json,sys; sys.exit(supervise(Pool(json.loads(sys.argv[1])),1,2,None,(int(sys.argv[2]),sys.argv[3]),sys.argv[4]))"
            holder = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    code,
                    json.dumps(config),
                    str(owner.pid),
                    start_time(owner.pid),
                    str(ready),
                ],
                env=dict(
                    os.environ,
                    PYTHONPATH=sys.path[0],
                    PATH=str(self.root) + ":" + os.environ["PATH"],
                ),
            )
            self.assertEqual(holder.wait(timeout=6), 124)
            owner.wait(timeout=2)
            self.assertFalse(list(self.pool.state.glob("*.claim")))
        finally:
            for child in (owner, holder):
                if child and child.poll() is None:
                    child.kill()
                    child.wait()

    def test_reserved_window_boundaries(self):
        def at(hour, minute=0):
            return datetime(2026, 11, 12, hour, minute, tzinfo=timezone.utc)

        self.assertTrue(fits_router_window(at(4), 3600))
        self.assertFalse(fits_router_window(at(4), 3601))
        self.assertFalse(fits_router_window(at(5), 1))
        self.assertTrue(fits_router_window(at(6, 30), 3600))
        self.assertFalse(fits_router_window(at(23), 7 * 3600))


if __name__ == "__main__":
    unittest.main()
