#!/usr/bin/env python3
"""Coordinate one job's two host leases; retry busy resources, never queue jobs.

The inventory is operator-owned. Both hosts must be prepared before activation,
and both must acknowledge activation before the job can start. An interrupted
active channel leaves claims quarantined, including when SSH disappears.
"""

import argparse
import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from gpu_lease import atomic_json, finish_owner, start_time
from node_lease import inventory


class Peer:
    def __init__(self, command):
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.pending = b""
        self.grant = None

    def read(self, timeout=30):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise TimeoutError("node lease response timed out")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError("node lease channel closed")
            self.pending += chunk
            if len(self.pending) > 65536:
                raise ValueError("node lease response is too large")
        line, self.pending = self.pending.split(b"\n", 1)
        return json.loads(line)

    def send(self, value):
        self.process.stdin.write(json.dumps(value).encode() + b"\n")
        self.process.stdin.flush()

    def close(self, finished, timeout):
        try:
            if self.process.poll() is None and not self.process.stdin.closed:
                self.send({"action": "release", "finished": finished})
                self.process.stdin.close()
            return self.process.wait(timeout=timeout) == 0
        except (BrokenPipeError, OSError, subprocess.TimeoutExpired):
            # Killing an uncertain holder never authorizes reuse of its claim.
            self.process.kill()
            self.process.wait()
            return False
        finally:
            self.selector.close()
            self.process.stdout.close()
            if not self.process.stdin.closed:
                self.process.stdin.close()


def rdma_pairs(config):
    pairs = config.get("rdma_pairs")
    if not isinstance(pairs, list) or not pairs:
        raise ValueError(
            "job inventory must declare qualified coordinator/worker rdma_pairs"
        )
    seen = set()
    for pair in pairs:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or any(
                not isinstance(nic, str) or not re.fullmatch(r"mlx5_[0-9]+", nic)
                for nic in pair
            )
            or tuple(pair) in seen
        ):
            raise ValueError(
                "rdma_pairs must contain distinct [coordinator NIC, worker NIC] pairs"
            )
        seen.add(tuple(pair))
    return pairs


def commands(config, count, pair):
    host = config["worker_ssh_host"]
    if not isinstance(host, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.@-]*", host
    ):
        raise ValueError("worker_ssh_host must be an SSH host alias")
    helper = str(Path(__file__).resolve().with_name("node_lease.py"))
    command = ["python3", helper, "--count", str(count), "--rdma"]
    # Install the same immutable release at the same path on both hosts.
    remote = [
        "ssh",
        "-T",
        "-oBatchMode=yes",
        "-oConnectTimeout=10",
        "-oServerAliveInterval=5",
        "-oServerAliveCountMax=2",
        host,
        "exec " + shlex.join([*command, "--rdma-nic", pair[1]]),
    ]
    return [[*command, "--rdma-nic", pair[0]], remote]


def load_job(path):
    job = json.loads(Path(path).read_text())
    if (
        job.get("version") != 1
        or not re.fullmatch(r"[0-9a-f]{32}", job.get("id", ""))
        or len(job.get("nodes", [])) != 2
        or not job.get("owner_start")
        or start_time(job["owner_pid"]) != job["owner_start"]
    ):
        raise ValueError("invalid or expired two-node job lease")
    return job


def supervise(config, count, owner, ready, wait_seconds=21600, peer_commands=None):
    for field in ("max_lease_seconds", "drain_seconds"):
        if type(config.get(field)) is not int or config[field] <= 0:
            raise ValueError(f"{field} must be a positive integer")
    if type(count) is not int or not 1 <= count <= 64:
        raise ValueError("count must be 1..64")
    stopping = False

    def stop(*_):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)

    def alive():
        return not stopping and start_time(owner[0]) == owner[1]

    ready = Path(ready)
    manifest = ready.with_name("job.json")
    peers, published, clean = [], False, False
    rc = 1
    deadline = time.monotonic() + wait_seconds
    retry_seconds = 1
    pairs = rdma_pairs(config)
    pair_index = 0
    try:
        while alive() and time.monotonic() < deadline:
            pair = pairs[pair_index]
            commands_to_run = (
                peer_commands(pair)
                if peer_commands is not None
                else commands(config, count, pair)
            )
            if len(commands_to_run) != 2:
                raise ValueError("two node commands are required")
            busy = False
            for index, command in enumerate(commands_to_run):
                peer = Peer(command)
                peers.append(peer)
                response = peer.read()
                if response == {"status": "busy"}:
                    busy = True
                    break
                if (
                    response.get("status") != "prepared"
                    or len(response["grant"]["devices"]) != count
                    or response["grant"]["rdma"]["nic"] != pair[index]
                ):
                    raise ValueError("unexpected node lease response")
                if response["lease_seconds"] < config["max_lease_seconds"]:
                    raise ValueError(
                        "node lease duration is shorter than the job budget"
                    )
                peer.grant = response
            if not busy:
                break
            # Release the first host before waiting for the second. No partial
            # allocations are retained between attempts and no queue is created.
            results = [
                peer.close(True, config["drain_seconds"] + 100) for peer in peers
            ]
            peers = []
            # Busy is exit 75; only prepared peers need a successful cleanup.
            if not results[0] and len(results) > 1:
                raise RuntimeError("partial allocation cleanup failed")
            pair_index = (pair_index + 1) % len(pairs)
            if pair_index:
                continue
            # No claims or peer channels are held during bounded backoff.
            until = min(deadline, time.monotonic() + retry_seconds)
            while alive() and time.monotonic() < until:
                time.sleep(min(0.2, max(0, until - time.monotonic())))
            retry_seconds = min(30, retry_seconds * 2)
        else:
            return 130 if stopping else 75
        if not alive():
            return 130
        if peers[0].grant["host_id"] == peers[1].grant["host_id"]:
            raise ValueError("two-node job resolved to the same physical host")
        deadline = time.monotonic() + config["max_lease_seconds"]
        for peer in peers:
            peer.send({"action": "activate"})
            if peer.read() != {"status": "active"}:
                raise ValueError("node activation failed")
        job = {
            "version": 1,
            "id": uuid.uuid4().hex,
            "owner_pid": os.getpid(),
            "owner_start": start_time(os.getpid()),
            "worker_ssh_host": config["worker_ssh_host"],
            "nodes": [peer.grant for peer in peers],
        }
        atomic_json(manifest, job)
        # Mark potentially published before writing: a partial publication is
        # conservatively quarantined rather than mistaken for an unused grant.
        published = True
        atomic_json(ready, {"job_lease": str(manifest)})
        while alive() and time.monotonic() < deadline:
            if any(peer.process.poll() is not None for peer in peers):
                raise RuntimeError("a node holder exited during the job")
            time.sleep(0.2)
        rc = 130 if stopping else (0 if not alive() else 124)
    finally:
        if published:
            clean = finish_owner(owner, manifest.with_suffix(".finished"))
        for peer in peers:
            if peer.process.poll() is None:
                try:
                    peer.send({"action": "release", "finished": clean or not published})
                    peer.process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass  # close() still verifies each holder's exit status.
        results = [
            peer.close(clean or not published, config["drain_seconds"] + 100)
            for peer in peers
        ]
        if (published and not clean) or (results and not all(results)):
            rc = 1
            print(
                "Node cleanup uncertain; claims retained for operator inspection",
                file=sys.stderr,
            )
        ready.unlink(missing_ok=True)
        if clean and all(results):
            manifest.unlink(missing_ok=True)
            manifest.with_suffix(".finished").unlink(missing_ok=True)
    return rc


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/etc/amd-ci/job-pool.json")
    parser.add_argument("--count", type=int, required=True)
    parser.add_argument("--owner-pid", type=int, required=True)
    parser.add_argument("--owner-start", required=True)
    parser.add_argument("--ready", required=True)
    args = parser.parse_args()
    if args.owner_pid <= 1 or args.owner_pid == os.getpid():
        parser.error("owner must be a different, non-init process")
    os.umask(0o007)
    return supervise(
        inventory(args.config),
        args.count,
        (args.owner_pid, args.owner_start),
        args.ready,
    )


if __name__ == "__main__":
    sys.exit(main())
