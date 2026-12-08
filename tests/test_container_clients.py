"""Admission cleanup and optional pinned-client tests; Docker itself is a stub.

Set AMD_CI_TEST_DOCKER_PLUGIN to a Docker plugin v5.14.0 checkout and
AMD_CI_TEST_ACTIONS_HOOK to the built official hook described in shared/README.md.
"""

import json
import os
import pty
import signal
import shutil
import sys
import time
from pathlib import Path
import subprocess
import unittest

import test_gpu_lease as fixtures
from container_policy import buildkite_env


class ContainerClientsTest(unittest.TestCase):
    setUp = fixtures.LeaseTest.setUp
    acquire = fixtures.LeaseTest.acquire

    def test_shared_supervisor_survives_hook_terminal_close(self):
        repo = Path(__file__).resolve().parents[1]
        runtime = self.root / "runtime"
        (runtime / "shared").mkdir(parents=True)
        pid_file, ack = self.root / "holder-pid", self.root / "alive"
        # Only the allocator is substituted. Exercise the real shell launcher,
        # controlling terminal and Python's explicit SIGHUP handler.
        (runtime / "shared/job_lease.py").write_text(
            "import json,os,signal,sys,time\nfrom pathlib import Path\n"
            "signal.signal(signal.SIGHUP, lambda *_: sys.exit(1))\n"
            f"signal.signal(signal.SIGUSR1, lambda *_: Path({str(ack)!r}).touch())\n"
            f"Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "Path(sys.argv[sys.argv.index('--ready')+1]).write_text("
            "json.dumps({'job_lease':'unused'}))\n"
            "time.sleep(30)\n"
        )
        hook = self.root / "pre-command"
        hook.write_text(
            (repo / "buildkite/shared-gpu-pre-command")
            .read_text()
            .replace("/usr/local/lib/amd-ci", str(runtime))
        )
        bootstrap = self.root / "buildkite-agent"
        bootstrap.write_text(f'#!/bin/bash\nbash "{hook}"\nstatus=$?\nexit "$status"\n')
        env = dict(
            os.environ, AMD_CI_NODES="2", AMD_CI_GPU_COUNT="1", BUILDKITE_PLUGINS="[]"
        )
        child, terminal = pty.fork()
        if child == 0:
            os.execve("/bin/bash", ["bash", str(bootstrap), "bootstrap"], env)
        holder = None
        finished = 0
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                finished, status = os.waitpid(child, os.WNOHANG)
                if finished:
                    break
                time.sleep(0.05)
            else:
                self.fail("hook did not return after publishing its grant")
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            holder = int(pid_file.read_text())
            try:
                os.kill(holder, signal.SIGUSR1)
            except ProcessLookupError:
                self.fail("supervisor died with the hook terminal")
            until = time.monotonic() + 2
            while not ack.exists() and time.monotonic() < until:
                time.sleep(0.05)
            self.assertTrue(ack.exists(), "supervisor died with the hook terminal")
        finally:
            os.close(terminal)
            if not holder and pid_file.exists():
                holder = int(pid_file.read_text())
            if holder:
                try:
                    os.kill(holder, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if not finished:
                try:
                    os.kill(child, signal.SIGTERM)
                    os.waitpid(child, 0)
                except (ProcessLookupError, ChildProcessError):
                    pass

    def docker_stub(self):
        log = self.root / "docker.jsonl"
        docker = self.root / "docker"
        docker.write_text(
            "#!/usr/bin/python3\nimport json,sys\n"
            f"with open({str(log)!r},'a') as f: f.write(json.dumps(sys.argv[1:])+'\\n')\n"
            "if sys.argv[1]=='create': print('owned-container')\n"
            "if sys.argv[1:3]==['network','create']: print('owned-network')\n"
        )
        docker.chmod(0o755)
        return log, dict(os.environ, PATH=str(self.root) + ":" + os.environ["PATH"])

    def test_shared_policy_failure_releases_unused_grant(self):
        self.policy_failure_releases_unused_grant(native=False)

    def test_missing_completion_keeps_unused_grant_quarantined(self):
        self.policy_failure_releases_unused_grant(
            native=False, completion_available=False
        )

    @unittest.skipUnless(
        os.environ.get("AMD_CI_TEST_BUILDKITE_AGENT"),
        "native Buildkite agent not supplied",
    )
    def test_native_bootstrap_policy_failure_releases_unused_grant(self):
        self.policy_failure_releases_unused_grant(native=True)

    def policy_failure_releases_unused_grant(self, native, completion_available=True):
        repo = Path(__file__).resolve().parents[1]
        runtime = self.root / "runtime"
        shutil.copytree(repo / "shared", runtime / "shared")
        config = self.root / "pool.json"
        config.write_text(json.dumps(self.config))
        source = runtime / "shared/gpu_lease.py"
        source.write_text(
            source.read_text()
            .replace("/etc/amd-ci/gpu-pool.json", str(config))
            .replace("OWNER_GRACE_SECONDS = 60", "OWNER_GRACE_SECONDS = 1")
            .replace(
                "config_path.stat().st_uid != 0",
                "config_path.stat().st_uid != os.getuid()",
            )
        )
        (runtime / "buildkite").mkdir()
        completion = runtime / "buildkite/pre-exit"
        completion.write_text(
            (repo / "buildkite/pre-exit")
            .read_text()
            .replace("/usr/local/lib/amd-ci", str(runtime))
        )
        completion.chmod(0o755)
        if not completion_available:
            completion.unlink()
        hooks = self.root / "hooks"
        hooks.mkdir()
        for name, source_name in (
            ("pre-command", "shared-gpu-pre-command"),
            ("pre-exit", "pre-exit"),
        ):
            hook = hooks / name
            hook.write_text(
                (repo / "buildkite" / source_name)
                .read_text()
                .replace("/usr/local/lib/amd-ci", str(runtime))
            )
            hook.chmod(0o755)
        _, env = self.docker_stub()
        env = {k: v for k, v in env.items() if not k.startswith("BUILDKITE_")}
        env.update(
            BUILDKITE_ORGANIZATION_SLUG="lease-test",
            BUILDKITE_PIPELINE_SLUG="lease-test",
            BUILDKITE_PIPELINE_PROVIDER="github",
            AMD_CI_NODES="1",
            AMD_CI_GPU_COUNT="1",
            BUILDKITE_BUILD_CHECKOUT_PATH=str(self.root),
            BUILDKITE_JOB_ID="12345678-1234-1234-1234-123456789012",
            BUILDKITE_PLUGINS='[{"docker#v5.14.0":{"privileged":true}}]',
        )
        command = [
            os.environ.get("AMD_CI_TEST_BUILDKITE_AGENT", "buildkite-agent"),
            "bootstrap",
            "--repository",
            str(self.root),
            "--commit",
            "HEAD",
            "--branch",
            "main",
            "--agent",
            "lease-test",
            "--build-path",
            str(self.root / "builds"),
            "--phases",
            "command",
            "--hooks-path",
            str(hooks),
            "--plugins-path",
            str(self.root / "plugins"),
            "--sockets-path",
            str(self.root / "sockets"),
            "--command",
            "true",
        ]
        if not native:
            # Model the synchronous owner/hook relationship without requiring
            # Buildkite in CPU CI. Failed hook exports are intentionally absent.
            bootstrap = self.root / "buildkite-agent-bootstrap.py"
            bootstrap.write_text(
                "import subprocess,sys\n"
                "result=subprocess.run(['bash',sys.argv[1]+'/pre-command'])\n"
                "subprocess.run(['bash',sys.argv[1]+'/pre-exit'])\n"
                "sys.exit(result.returncode)\n"
            )
            command = [sys.executable, str(bootstrap), str(hooks)]
        result = subprocess.run(
            command, env=env, cwd=self.root, capture_output=True, text=True, timeout=12
        )
        self.assertEqual(
            result.returncode,
            1 if completion_available else 127,
            result.stdout + result.stderr,
        )
        self.assertIn("shared preset must not set", result.stdout + result.stderr)
        until = time.monotonic() + 4
        while time.monotonic() < until:
            grants = []
            for path in self.pool.state.glob("*.json"):
                try:
                    grants.append(json.loads(path.read_text()))
                except FileNotFoundError:
                    pass  # Successful cleanup can unlink between listing and read.
            if not any(
                fixtures.start_time(grant["owner_pid"]) == grant["owner_start"]
                for grant in grants
            ):
                break
            time.sleep(0.05)
        else:
            self.fail("lease supervisor did not finish")
        self.assertEqual(
            bool(list(self.pool.state.glob("*.claim"))),
            not completion_available,
            result.stdout + result.stderr,
        )

    @unittest.skipUnless(
        os.environ.get("AMD_CI_TEST_DOCKER_PLUGIN"), "pinned Docker plugin not supplied"
    )
    def test_real_buildkite_plugin_arguments(self):
        grant = self.acquire(2).grant
        log, env = self.docker_stub()
        env.update(
            {
                "AMD_CI_GPU_COUNT": "2",
                "BUILDKITE_PLUGINS": '[{"docker#v5.14.0":{}}]',
                "BUILDKITE_JOB_ID": "12345678-1234-1234-1234-123456789012",
                "BUILDKITE_COMMAND": "echo test",
                "BUILDKITE_PLUGIN_DOCKER_IMAGE": "test-image",
                "BUILDKITE_PLUGIN_DOCKER_RUN_LABELS": "false",
                "BUILDKITE_PLUGIN_DOCKER_TTY": "false",
                "BUILDKITE_PLUGIN_DOCKER_ENVIRONMENT_0": "AMD_CI_GPU_LEASE_ID",
            }
        )
        env.update(buildkite_env(grant, env))
        result = subprocess.run(
            ["bash", str(Path(env["AMD_CI_TEST_DOCKER_PLUGIN"]) / "hooks/command")],
            env=env,
            cwd=self.root,
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        args = json.loads(log.read_text().splitlines()[-1])
        self.assertEqual(args[0], "run")
        self.assertIn("/dev/dri/renderD129", args)
        self.assertNotIn("/dev/dri", args)
        self.assertIn("--cpus=4", args)
        self.assertIn(f"--memory={grant['memory_bytes']}", args)
        self.assertIn("com.buildkite.job-id=" + env["BUILDKITE_JOB_ID"], args)
        self.assertIn("AMD_CI_GPU_LEASE_ID", args)


if __name__ == "__main__":
    unittest.main()
