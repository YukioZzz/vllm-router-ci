#!/usr/bin/env python3
"""Acquire at container preparation, carry the grant through Actions hook state."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

from container_policy import github_input, github_request
from gpu_lease import atomic_json, load_grant, start_time, terminate_group

STATE_KEY = "amdCiGpuLease"


def worker_owner():
    pid = os.getppid()
    while pid > 1:
        command = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if any(Path(os.fsdecode(arg)).name == "Runner.Worker" for arg in command):
            started = start_time(pid)
            if started is not None:
                return pid, started
        status = Path(f"/proc/{pid}/status").read_text().splitlines()
        pid = int(next(line.split()[1] for line in status if line.startswith("PPid:")))
    raise ValueError("shared container admission requires a Runner.Worker ancestor")


def run(message, node):
    delegate = os.environ.get("AMD_CI_DOCKER_HOOK", "")
    if not Path(delegate).is_file():
        raise ValueError("a pinned Actions Docker hook is required")
    command = message.get("command")
    state = dict(message.get("state") or {})
    lease_path = state.pop(STATE_KEY, None)
    message = dict(message, state=state)
    path = os.environ["PATH"]
    if command == "prepare_job" or (command == "cleanup_job" and lease_path):
        guard = Path(__file__).resolve().parents[1] / "github-actions/bin/docker"
        if not guard.is_file() or not os.access(guard, os.X_OK):
            print(f"Missing executable Actions Docker guard: {guard}", file=sys.stderr)
            return 1
        path = f"{guard.parent}{os.pathsep}{path}"
    holder = None
    native = None
    ready = None
    prepared = False
    phase = "request validation"
    try:
        if command == "prepare_job":
            if lease_path:
                raise ValueError("job already has a GPU lease")
            count = github_request(message)
            phase = "runner capacity"
            if count is not None and count > int(os.environ["AMD_CI_RUNNER_GPU_COUNT"]):
                raise ValueError("job GPU count exceeds the runner capacity")
            response = Path(message["responseFile"])
            phase = "Worker ownership"
            owner_pid, owner_start = worker_owner()
            directory = Path(tempfile.mkdtemp(prefix="amd-ci-actions-"))
            ready = directory / "ready.json"
            print(f"GPU admission log: {directory / 'holder.log'}", file=sys.stderr)
            phase = "GPU admission (see holder log)"
            with (directory / "holder.log").open("wb") as log:
                holder = subprocess.Popen(
                    [
                        sys.executable,
                        str(Path(__file__).with_name("gpu_lease.py")),
                        *(
                            ["--actions-exclusive"]
                            if count is None
                            else ["--count", str(count)]
                        ),
                        "--owner-pid",
                        str(owner_pid),
                        "--owner-start",
                        owner_start,
                        "--ready",
                        str(ready),
                        "--avoid-router-window",
                    ],
                    stdin=subprocess.DEVNULL,
                    # Runner's finalizer kills tracked job processes before
                    # Worker exits. Only this owner-bound supervisor must survive
                    # that sweep to verify cleanup and release the claims.
                    env={
                        k: v for k, v in os.environ.items() if k != "RUNNER_TRACKING_ID"
                    },
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
            while not ready.exists():
                if holder.poll() is not None:
                    raise RuntimeError(
                        "GPU admission ended without a grant; see holder log"
                    )
                time.sleep(0.1)
            lease_path = json.loads(ready.read_text())["lease"]
        elif not lease_path:
            if command == "cleanup_job":
                # Preparation can fail before a grant or native container exists.
                return 0
            raise ValueError("missing Actions GPU lease state")

        phase = "lease state"
        grant = load_grant(lease_path)
        payload = github_input(message, grant)
        phase = "native container hook"
        native = subprocess.Popen(
            [node, delegate],
            stdin=subprocess.PIPE,
            start_new_session=True,
            env=dict(os.environ, PATH=path, RUNNER_NAME=f"amd-ci-lease-{grant['id']}"),
        )
        native.communicate(json.dumps(payload).encode())
        terminate_group(native)
        result_code = native.returncode
        native = None
        if result_code:
            return result_code
        if command == "prepare_job":
            result = json.loads(response.read_text())
            result.setdefault("state", {})[STATE_KEY] = lease_path
            atomic_json(response, result)
            prepared = True
        elif command == "cleanup_job":
            Path(lease_path).with_suffix(".finished").touch()
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        # Fixed phases identify the failing boundary without exposing payloads.
        print(
            f"Actions GPU hook failed during {phase}: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 1
    finally:
        # Stop native hook descendants before acknowledging failed startup.
        # The supervisor still waits for Worker exit, cleans labelled resources
        # and checks VRAM; a failed cleanup keeps the GPU claims quarantined.
        if native is not None:
            terminate_group(native)
        if command == "prepare_job" and not prepared and holder is not None:
            if ready.exists():
                failed_lease = Path(json.loads(ready.read_text())["lease"])
                load_grant(failed_lease)
                failed_lease.with_suffix(".finished").touch()
            else:
                # Do not wait here: the holder may be waiting for this Worker.
                holder.terminate()


def main():
    def cancel(_signum, _frame):
        raise InterruptedError("Actions container hook cancelled")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, cancel)
    try:
        return run(json.load(sys.stdin), sys.argv[1])
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        # Hook payloads and native arguments may contain registry credentials.
        print(f"Actions GPU hook failed: {type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
