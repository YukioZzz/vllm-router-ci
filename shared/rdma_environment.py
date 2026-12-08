#!/usr/bin/env python3
"""Translate a live paired grant into the RDMA harness's existing variables."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from container_policy import options
from gpu_lease import load_grant
from job_lease import load_job
from node_lease import rdma_slots


def node_grant(path):
    grant = load_grant(path)
    rdma_slots({"rdma_slots": [grant["rdma"]]})
    return grant


def assignments(job, grants):
    values = {"WORKER_SSH_HOST": job["worker_ssh_host"]}
    arrays = {}
    for index, (role, grant) in enumerate(zip(("P", "D"), grants, strict=True)):
        if grant != job["nodes"][index]["grant"]:
            raise ValueError("node grant changed after admission")
        slot = grant["rdma"]
        rdma_slots({"rdma_slots": [slot]})
        values[f"{role}_GPU_COUNT"] = str(len(grant["devices"]))
        server = dict(grant)
        if role == "P":
            # The eval container overlaps prefill. Split, rather than double,
            # the local grant's CPU/RAM budget. This lane uses a small model.
            if grant["cpus"] < 2 or grant["memory_bytes"] <= 2 * 1024**3:
                raise ValueError("coordinator grant needs >=2 CPUs and >2 GiB RAM")
            server["cpus"] -= 1
            server["memory_bytes"] -= 2 * 1024**3
            evaluation = dict(grant, cpus=1, memory_bytes=2 * 1024**3)
            arrays["EVAL_DOCKER_ARGS"] = [
                arg for arg in options(evaluation) if not arg.startswith("--device=")
            ]
        arrays[f"{role}_DOCKER_ARGS"] = [
            *options(server),
            "--network=host",
            "--device=/dev/infiniband/rdma_cm",
            "--device=" + slot["uverbs"],
            "-e",
            f"MORI_DEVICE_NIC={slot['nic']}",
            "-e",
            f"GLOO_SOCKET_IFNAME={slot['interface']}",
            "-e",
            "HIP_VISIBLE_DEVICES=" + ",".join(map(str, range(len(grant["devices"])))),
        ]
        if role == "P":
            values.update(
                COORDINATOR_FABRIC_IP=slot["address"],
                HF_CACHE_DIR=grant["model_cache"],
                PREFILL_CONTAINER="amd-ci-p-" + grant["id"],
                EVAL_CONTAINER="amd-ci-eval-" + grant["id"],
                PREFILL_PORT=slot["port_base"],
                ROUTER_PORT=slot["port_base"] + 1,
                ROUTER_METRICS_PORT=slot["port_base"] + 5,
                PROXY_PING_PORT=slot["port_base"] + 2,
                PREFILL_HANDSHAKE_PORT=slot["port_base"] + 3,
                PREFILL_NOTIFY_PORT=slot["port_base"] + 4,
            )
        else:
            values.update(
                WORKER_FABRIC_IP=slot["address"],
                WORKER_HF_CACHE_DIR=grant["model_cache"],
                DECODE_CONTAINER="amd-ci-d-" + grant["id"],
                DECODE_PORT=slot["port_base"],
                DECODE_HANDSHAKE_PORT=slot["port_base"] + 3,
                DECODE_NOTIFY_PORT=slot["port_base"] + 4,
            )
    return "\n".join(
        [f"{key}={shlex.quote(str(value))}" for key, value in values.items()]
        + [f"{key}=({shlex.join(value)})" for key, value in arrays.items()]
    )


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "node":
        json.dump(node_grant(sys.argv[2]), sys.stdout)
        return
    if sys.argv[1:]:
        raise ValueError("expected no arguments or node <grant-path>")
    job = load_job(os.environ["AMD_CI_JOB_LEASE"])
    remote = ["python3", str(Path(__file__).resolve()), "node", job["nodes"][1]["path"]]
    result = subprocess.check_output(
        [
            "ssh",
            "-T",
            "-oBatchMode=yes",
            "-oConnectTimeout=10",
            job["worker_ssh_host"],
            "exec " + shlex.join(remote),
        ],
        timeout=30,
        text=True,
    )
    print(assignments(job, [node_grant(job["nodes"][0]["path"]), json.loads(result)]))


if __name__ == "__main__":
    main()
