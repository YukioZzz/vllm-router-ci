#!/usr/bin/env python3
"""One host's lease over a private stdin/stdout channel; no scheduling queue.

EOF after activation is uncertain cleanup, never permission to reuse resources.
The peer is the trusted job supervisor, not a workload/container.
"""

import argparse
import fcntl
import ipaddress
import json
import os
import re
import selectors
import signal
import sys
import time
from pathlib import Path

from gpu_lease import OWNER_GRACE_SECONDS, Pool, atomic_json, cleanup_resources, lock


def host_identity():
    identity = Path("/etc/machine-id").read_text().strip()
    if not re.fullmatch(r"[0-9a-f]{32}", identity):
        raise ValueError("host must have a valid machine-id")
    return identity


def inventory(path):
    path = Path(path)
    for item in (path, *path.parents):
        st = item.lstat()
        if item.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise ValueError("inventory must be controlled by root, including parents")
    return json.loads(path.read_text())


def rdma_slots(config):
    slots = config.get("rdma_slots", [])
    if not slots:
        raise ValueError("RDMA slot inventory is required")
    nics, devices, ports = set(), set(), set()
    for slot in slots:
        if not isinstance(slot, dict) or set(slot) != {
            "nic",
            "uverbs",
            "interface",
            "address",
            "port_base",
        }:
            raise ValueError("invalid RDMA slot fields")
        if not re.fullmatch(r"mlx5_[0-9]+", slot["nic"]) or slot["nic"] in nics:
            raise ValueError("RDMA NIC slots must be unique")
        if (
            not re.fullmatch(r"/dev/infiniband/uverbs[0-9]+", slot["uverbs"])
            or slot["uverbs"] in devices
        ):
            raise ValueError("RDMA slot must name an individual uverbs device")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", slot["interface"]):
            raise ValueError("invalid RDMA interface")
        ipaddress.IPv4Address(slot["address"])
        base = slot["port_base"]
        if type(base) is not int or not 1024 <= base <= 65504:
            raise ValueError("invalid RDMA port block")
        block = set(range(base, base + 32))
        if block & ports:
            raise ValueError("overlapping RDMA port blocks")
        nics.add(slot["nic"])
        devices.add(slot["uverbs"])
        ports.update(block)
    return slots


def acquire(pool, count, rdma, nic=None):
    if not rdma:
        return pool.acquire(count)
    slots = rdma_slots(pool.config)
    if nic is not None:
        slots = [slot for slot in slots if slot["nic"] == nic]
        if not slots:
            raise ValueError(f"requested RDMA NIC is not in this host inventory: {nic}")
    for slot in slots:
        claim = pool.state / (slot["nic"] + ".claim")
        fd = lock(pool.state / (slot["nic"] + ".lock"), fcntl.LOCK_EX)
        if fd is None:
            continue
        lease = None
        try:
            if claim.exists():
                continue
            lease = pool.acquire(count)
            if lease is None:
                return None
            lease.descriptors.append(fd)
            fd = None
            with claim.open("x") as stream:
                stream.write(lease.token + "\n")
            lease.claims.append(claim)
            lease.grant["rdma"] = dict(slot)
            atomic_json(lease.path, lease.grant)
            return lease
        except BaseException:
            if lease:
                lease.release(False)
            raise
        finally:
            if fd is not None:
                os.close(fd)
    return None


def serve(
    pool, count, rdma, input_stream=sys.stdin, output_stream=sys.stdout, *, nic=None
):
    identity = host_identity()
    lease = acquire(pool, count, rdma, nic)
    if lease is None:
        print(json.dumps({"status": "busy"}), file=output_stream, flush=True)
        return 75
    activated, finished, clean = False, False, False
    stopping = False

    def stop(*_args):
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, stop)
    selector = selectors.DefaultSelector()
    selector.register(input_stream, selectors.EVENT_READ)
    deadline = time.monotonic() + pool.config["max_lease_seconds"]
    pending = b""
    try:
        print(
            json.dumps(
                {
                    "status": "prepared",
                    "path": str(lease.path),
                    "grant": lease.grant,
                    "lease_seconds": pool.config["max_lease_seconds"],
                    "host_id": identity,
                }
            ),
            file=output_stream,
            flush=True,
        )
        while not stopping and time.monotonic() < deadline:
            if not selector.select(min(0.2, max(0, deadline - time.monotonic()))):
                continue
            chunk = os.read(input_stream.fileno(), 65536)
            if not chunk:
                break
            pending += chunk
            if len(pending) > 65536:
                raise ValueError("lease message is too large")
            if b"\n" not in pending:
                continue
            line, pending = pending.split(b"\n", 1)
            # One request/ack at a time. Reject pipelining rather than allowing
            # buffered transitions to bypass the deadline/EOF checks.
            if pending:
                raise ValueError("lease messages must wait for acknowledgement")
            message = json.loads(line)
            if message == {"action": "activate"} and not activated:
                activated = True
                # Let the coordinator terminate its owner and collect pre-exit
                # before a healthy node independently quarantines the grant.
                deadline = (
                    time.monotonic()
                    + pool.config["max_lease_seconds"]
                    + OWNER_GRACE_SECONDS
                    + 5
                )
                print('{"status":"active"}', file=output_stream, flush=True)
            elif (
                set(message) == {"action", "finished"}
                and message["action"] == "release"
                and type(message["finished"]) is bool
            ):
                finished = message["finished"]
                break
            else:
                raise ValueError("invalid lease transition")
    finally:
        selector.close()
        try:
            cleanup_resources(lease)
            until = time.monotonic() + pool.config["drain_seconds"]
            while time.monotonic() < until:
                if all(pool.idle(gpu) for gpu in lease.gpus):
                    clean = (not activated) or finished
                    break
                time.sleep(0.1)
        finally:
            lease.release(clean)
    return 0 if clean else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", required=True, type=int)
    parser.add_argument("--rdma", action="store_true")
    parser.add_argument("--rdma-nic")
    parser.add_argument("--config", default="/etc/amd-ci/gpu-pool.json")
    args = parser.parse_args()
    if args.rdma_nic and not args.rdma:
        parser.error("--rdma-nic requires --rdma")
    os.umask(0o007)
    return serve(Pool(inventory(args.config)), args.count, args.rdma, nic=args.rdma_nic)


if __name__ == "__main__":
    sys.exit(main())
