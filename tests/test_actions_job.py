"""Real hook subprocesses and flock, with temporary inventory and stub Docker."""

import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import unittest
import uuid

import test_gpu_lease as fixtures
import test_container_clients as clients


class ActionsJobTest(unittest.TestCase):
    acquire = fixtures.LeaseTest.acquire

    def setUp(self):
        fixtures.LeaseTest.setUp(self)
        self.config["max_lease_seconds"] = 30
        repo = Path(__file__).resolve().parents[1]
        self.runtime = self.root / "runtime"
        for name in ("shared", "github-actions"):
            shutil.copytree(repo / name, self.runtime / name)
        config = self.root / "pool.json"
        config.write_text(json.dumps(self.config))
        source = self.runtime / "shared/gpu_lease.py"
        source.write_text(
            source.read_text()
            .replace("/etc/amd-ci/gpu-pool.json", str(config))
            .replace("OWNER_GRACE_SECONDS = 60", "OWNER_GRACE_SECONDS = 1")
            .replace(
                "config_path.stat().st_uid != 0",
                "config_path.stat().st_uid != os.getuid()",
            )
            .replace(
                "if avoid_window and not fits_router_window(",
                "if False and not fits_router_window(",
            )
        )
        self.log, self.env = clients.ContainerClientsTest.docker_stub(self)
        docker = self.root / "docker"
        self.guard = self.runtime / "github-actions/bin/docker"
        source = self.guard.read_text()
        self.assertIn("exec /usr/bin/docker", source)
        self.guard.write_text(source.replace("/usr/bin/docker", str(docker)))
        docker.write_text(
            docker.read_text()
            + """if sys.argv[1:3] == ['network', 'prune']:
    import fcntl, os
    from pathlib import Path
    # An independent open must contend with the wrapper until Docker exits.
    fd = os.open(Path(__file__).parent / 'runtime/github-actions/bin/docker', os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        pass
    else:
        sys.exit(12)
    if os.environ.get('FAIL_PRUNE'):
        sys.exit(9)
"""
            + "if sys.argv[1]=='ps': print('owned-container')\n"
            "if sys.argv[1]=='rm' and __import__('os').environ.get('FAIL_CLEANUP'): sys.exit(9)\n"
        )
        delegate = self.root / "delegate.js"
        delegate.write_text("""
const fs = require('fs');
const {spawnSync} = require('child_process');
const m = JSON.parse(fs.readFileSync(0, 'utf8'));
if (!process.env.RUNNER_TRACKING_ID) process.exit(10);
fs.appendFileSync(process.env.PHASES, m.command + '\\n');
if (m.command === 'prepare_job') {
  const mounts = m.args.container.systemMountVolumes;
  if (mounts.length !== 1 || mounts[0].targetVolumePath !== '/__t') process.exit(11);
  spawnSync('docker', ['create', ...m.args.container.createOptions.split(' ')]);
  if (process.env.MODE === 'start-failure') process.exit(7);
  if (process.env.MODE === 'cancel-start') {setInterval(() => {}, 1000);}
  else fs.writeFileSync(m.responseFile, JSON.stringify({state:{container:'owned-container'},isAlpine:false}));
} else if (m.state.container !== 'owned-container') process.exit(8);
if (m.command === 'prepare_job' || m.command === 'cleanup_job') {
  if (m.command === 'cleanup_job' && process.env.MODE === 'cleanup-hook-failure') process.env.FAIL_PRUNE = '1';
  const result = spawnSync('docker', ['network', 'prune', '--force', '--filter', 'label=' + process.env.RUNNER_NAME]);
  if (result.status !== 0) process.exit(result.status ?? 1);
}
""")
        self.worker = self.root / "Runner.Worker"
        self.worker.write_text("""
import json,os,signal,subprocess,sys
from pathlib import Path
child=None
def cancel(*args):
    if child is not None: child.terminate()
signal.signal(signal.SIGTERM,cancel)
root=Path(sys.argv[1]); response=root/'response.json'
response.touch()  # Runner creates the response file before invoking the hook.
state={}
messages=[{'command':'prepare_job','responseFile':str(response),'args':{'container':{
  'image':'test-image','workingDirectory':'/__w','systemMountVolumes':[
    {'sourceVolumePath':'/var/run/docker.sock','targetVolumePath':'/var/run/docker.sock'},
    {'sourceVolumePath':'/runner/_work/_tool','targetVolumePath':'/__t'}],
  'environmentVariables':{'AMD_CI_NODES':'1','AMD_CI_GPU_COUNT':os.environ.get('REQUEST_COUNT','1')}}}},
  {'command':'run_script_step','args':{'entryPoint':'bash','entryPointArgs':['-c','true'],
    'workingDirectory':'/__w','environmentVariables':{}}},
  {'command':'cleanup_job','args':{}}]
if os.environ.get('LEGACY'):
    c=messages[0]['args']['container']
    c['environmentVariables']={'HOME':'/github/home'}
    c['createOptions']='--device=/dev/kfd --device=/dev/dri --ipc=host'
rc=0
for m in messages:
    if rc and m['command'] != 'cleanup_job': continue
    m['state']=state
    child=subprocess.Popen(['node',str(root/'runtime/github-actions/gpu-container-hook.js')],stdin=subprocess.PIPE)
    child.communicate(json.dumps(m).encode())
    rc=rc or child.returncode
    if m['command']=='prepare_job' and child.returncode==0: state=json.loads(response.read_text())['state']
if os.environ.get('TEST_RUNNER_FINALIZER'):
    orphan=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],start_new_session=True)
    marker=('RUNNER_TRACKING_ID='+os.environ['RUNNER_TRACKING_ID']).encode()
    killed=[]
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name)==os.getpid(): continue
        try:
            if marker in (proc/'environ').read_bytes().split(bytes([0])):
                os.kill(int(proc.name),signal.SIGKILL); killed.append(int(proc.name))
        except OSError: pass
    orphan.wait(timeout=5)
    (root/'sweep.json').write_text(json.dumps({'orphan':orphan.pid,'killed':killed}))
sys.exit(rc)
""")
        self.env.update(
            AMD_CI_DOCKER_HOOK=str(delegate),
            AMD_CI_RUNNER_GPU_COUNT="1",
            RUNNER_NAME="test-shared-runner",
            GITHUB_WORKSPACE=str(self.root),
            PHASES=str(self.root / "phases"),
            TMPDIR=str(self.root),
            RUNNER_TRACKING_ID="test-" + uuid.uuid4().hex,
        )

    def launch(self):
        process = subprocess.Popen(
            [sys.executable, str(self.worker), str(self.root)],
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        def reap():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()

        self.addCleanup(reap)
        return process

    def wait_for(self, predicate):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            if predicate():
                return
            time.sleep(0.05)
        self.fail("condition not reached")

    def finish(self, worker, expected=0, quarantined=False):
        out, err = worker.communicate(timeout=20)
        self.assertEqual(worker.returncode, expected, (out + err).decode())

        def holders_stopped():
            for path in self.pool.state.glob("*.json"):
                try:
                    grant = json.loads(path.read_text())
                except FileNotFoundError:
                    continue
                if fixtures.start_time(grant["owner_pid"]) == grant["owner_start"]:
                    return False
            return True

        self.wait_for(holders_stopped)
        self.assertEqual(bool(list(self.pool.state.glob("*.claim"))), quarantined)

    def test_prepare_exec_cleanup_carries_state_between_processes(self):
        self.finish(self.launch())
        self.assertEqual(
            (self.root / "phases").read_text().splitlines(),
            ["prepare_job", "run_script_step", "cleanup_job"],
        )
        state = json.loads((self.root / "response.json").read_text())["state"]
        self.assertEqual(state["container"], "owned-container")
        self.assertIn("amdCiGpuLease", state)

        prunes = [
            args
            for args in map(json.loads, self.log.read_text().splitlines())
            if args[:2] == ["network", "prune"]
        ]
        label = Path(state["amdCiGpuLease"]).stem
        self.assertEqual(
            prunes,
            [["network", "prune", "--force", "--filter", f"label=amd-ci-lease-{label}"]]
            * 2,
        )

    def test_missing_prune_guard_fails_before_admission(self):
        self.guard.chmod(0o644)
        self.finish(self.launch(), expected=1)
        self.assertFalse(list(self.root.glob("amd-ci-actions-*")))
        self.assertFalse(self.log.exists())

    def test_cancel_while_another_runner_is_pruning(self):
        with self.guard.open() as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            worker = self.launch()
            # The stub creates a container before attempting the contested prune.
            response = self.root / "response.json"
            self.wait_for(lambda: response.exists() and response.stat().st_size)
            worker.terminate()
            self.finish(worker, expected=1)
            self.assertNotIn('"prune"', self.log.read_text())
        self.finish(self.launch())

    def test_pool_runner_uses_requested_count_or_legacy_exclusion(self):
        self.env["AMD_CI_RUNNER_GPU_COUNT"] = "4"
        self.finish(self.launch())
        for legacy in (False, True):
            self.log.unlink(missing_ok=True)
            if legacy:
                self.env["LEGACY"] = "yes"
            else:
                self.env["REQUEST_COUNT"] = "3"
            self.finish(self.launch())
            commands = [json.loads(line) for line in self.log.read_text().splitlines()]
            create = next(args for args in commands if args[0] == "create")
            self.assertEqual("--ipc=host" in create, legacy)
            self.assertEqual("--device=/dev/dri" in create, legacy)
            self.assertEqual(
                sum(k.startswith("--device=/dev/dri/render") for k in create),
                0 if legacy else 3,
            )
            self.assertTrue(any(k.startswith("--label=amd-ci-lease=") for k in create))

    def test_legacy_waiter_drains_readers_and_reopens_gate_on_cancel(self):
        self.env["LEGACY"] = "yes"
        other = self.acquire(1)
        worker = self.launch()

        def gated():
            lease = self.pool.acquire(1)
            if lease:
                lease.release(True)
            return lease is None

        self.wait_for(gated)
        self.assertFalse(self.log.exists())
        worker.terminate()
        worker.communicate(timeout=10)
        self.assertNotEqual(worker.returncode, 0)
        self.wait_for(lambda: not gated())
        self.assertEqual(fixtures.load_grant(other.path)["id"], other.token)
        self.assertFalse(self.log.exists())

    def test_invalid_request_never_starts_admission(self):
        self.env["REQUEST_COUNT"] = "2"
        self.finish(self.launch(), expected=1)
        self.assertFalse(list(self.root.glob("amd-ci-actions-*")))
        self.assertFalse(self.log.exists())

    def test_runner_finalizer_preserves_only_the_lease_supervisor(self):
        self.env["TEST_RUNNER_FINALIZER"] = "1"
        self.finish(self.launch())
        sweep = json.loads((self.root / "sweep.json").read_text())
        self.assertEqual(sweep["killed"], [sweep["orphan"]])

    def test_registration_error_identifies_boundary_without_payload(self):
        self.env["REQUEST_COUNT"] = "private-input-do-not-log"
        worker = self.launch()
        out, err = worker.communicate(timeout=20)
        self.assertEqual(worker.returncode, 1)
        self.assertIn(b"request validation", err)
        self.assertNotIn(b"private-input-do-not-log", out + err)
        self.assertFalse(list(self.root.glob("amd-ci-actions-*")))

    def test_cancel_while_waiting_does_not_touch_other_lease(self):
        other = self.acquire(4)
        worker = self.launch()
        self.wait_for(lambda: bool(list(self.root.glob("amd-ci-actions-*/holder.log"))))
        worker.terminate()
        out, err = worker.communicate(timeout=8)
        self.assertEqual(worker.returncode, 1, (out + err).decode())
        self.assertEqual(len(list(self.pool.state.glob("*.claim"))), 4)
        self.assertEqual(fixtures.load_grant(other.path)["id"], other.token)
        self.assertFalse(self.log.exists())
        # Releasing the other job must not let an abandoned waiter acquire.
        other.release(True)
        time.sleep(0.5)
        self.assertFalse(list(self.pool.state.glob("*.claim")))

    def test_partial_start_failure_is_cleaned_after_worker_exit(self):
        self.env["MODE"] = "start-failure"
        self.finish(self.launch(), expected=7)
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertTrue(any(args[0] == "create" for args in commands))
        self.assertIn(["rm", "-f", "owned-container"], commands)

    def test_cancel_during_container_start_cleans_partial_resources(self):
        self.env["MODE"] = "cancel-start"
        worker = self.launch()
        self.wait_for(lambda: self.log.exists())
        worker.terminate()
        self.finish(worker, expected=1)

    def test_cleanup_failure_quarantines_claim(self):
        self.env["FAIL_CLEANUP"] = "1"
        self.finish(self.launch(), quarantined=True)
        lease = self.acquire(3)
        self.assertNotIn("/dev/dri/renderD128", lease.grant["devices"])

    def test_failed_cleanup_prune_does_not_publish_completion(self):
        self.env["MODE"] = "cleanup-hook-failure"
        self.finish(self.launch(), expected=9, quarantined=True)

    @unittest.skipUnless(
        os.environ.get("AMD_CI_TEST_ACTIONS_HOOK"),
        "built official Actions hook not supplied",
    )
    def test_pinned_native_actions_hook(self):
        self.env["AMD_CI_DOCKER_HOOK"] = self.env["AMD_CI_TEST_ACTIONS_HOOK"]
        self.finish(self.launch())
        commands = [json.loads(line) for line in self.log.read_text().splitlines()]
        create = next(args for args in commands if args[0] == "create")
        self.assertIn("--device=/dev/dri/renderD128", create)
        self.assertNotIn("--privileged", create)
        self.assertNotIn("docker.sock", " ".join(create))
        self.assertIn("/runner/_work/_tool:/__t", " ".join(create))
        self.assertTrue(any(args[:2] == ["exec", "-i"] for args in commands))


if __name__ == "__main__":
    unittest.main()
