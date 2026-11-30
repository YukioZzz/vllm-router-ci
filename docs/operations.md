# Operations runbook

## Initial host preparation

1. Apply the matching file under `netplan/` to each host and run
   `netplan generate` before applying it.
2. Install the Buildkite package on both hosts, but leave the worker service
   disabled.
3. Create the coordinator-to-worker SSH key at
   `/var/lib/buildkite-agent/.ssh/vllm_router_ci_ed25519`, install its public key
   for the worker's `buildkite-agent` account, and populate strict
   `known_hosts`. Never commit either generated file.
4. Populate the pinned ROCm Docker image and `Qwen/Qwen3-0.6B` model cache on
   both hosts. The per-job readiness gate restores the exact image digest on
   both nodes if it is later pruned; pulling only the moving `nightly` tag does
   not satisfy this requirement.
5. Pin both hosts to the validated kernel with `kernel/pin-kernel.sh`, reboot,
   and run `kernel/verify-kernel.sh`.

## Coordinator readiness and activation

For existing SMG installations, a Router-only update must not run
`shared/stage-host-coordination.sh` or change SMG runner registrations, labels,
`.env`, hooks or services. Verify lock compatibility first; use the Buildkite
staging entry point only in a coordinated idle window. The initial-setup recipe
below applies only to fresh hosts, not upgrades.

For fresh hosts with no configured SMG hooks only, initialize coordination on
**both** machines:

```bash
sudo ./shared/stage-host-coordination.sh --initialize-smg-hooks
```

The bootstrap refuses existing hook files or runner hook settings before writing
anything. It is not a shared-GPU rollout or upgrade command.

This fresh-host SMG job-start hook holds a host-local `flock` for the lifetime of its
`Runner.Worker`. Router's global pre-command hook atomically claims the
coordinator and worker locks for the lifetime of its Buildkite bootstrap. If
either SMG runner is busy, Router waits without touching its containers; if
Router owns the pair, a new SMG job waits before cleanup or GPU access.

The staged SMG cleanup only removes containers mounted from that runner's own
`_work` directory. It must never use an unfiltered `docker rm -f` because these
are shared hosts.

Stage and validate readiness without changing the agent service:

```bash
sudo ./buildkite/stage-coordinator-readiness.sh
```

If SMG already owns either host, install the files without probing occupied
GPUs, then run the normal command after that job finishes:

```bash
sudo ./buildkite/stage-coordinator-readiness.sh --defer-readiness
```

Activate only after the queue exists and the agent-registration token is
available through a protected file:

```bash
sudo BUILDKITE_AGENT_TOKEN_FILE=/secure/path/agent-token \
  ./buildkite/install-coordinator-agent.sh
```

The installer validates the Docker plugin contract, installs the token-bearing
configuration with mode `0640`, enables the coordinator agent, and restarts it.

Keep the worker agent disabled:

```bash
sudo systemctl disable --now buildkite-agent
```

## Routine checks

On the coordinator:

```bash
systemctl show buildkite-agent \
  -p ActiveState -p SubState -p After -p Requires
journalctl -u buildkite-agent -n 100 --no-pager
sudo -u buildkite-agent -H /usr/local/sbin/vllm-router-rocm-wait-ready
```

`vllm-router-rocm-wait-ready` first runs the fixed-reference image restorer on
the coordinator and worker, then validates kernels, drivers, GPU idleness,
Docker, model caches, and all RoCE rails. Image pulls are serialized so a
manual probe and a per-job hook cannot pull the same digest concurrently.

The per-job hook acquires the shared-host lease before this readiness check.
The systemd service intentionally waits only for network and Docker: an idle
agent may stay connected while SMG runs, and ownership begins only when
Buildkite assigns a Router job.

On the worker:

```bash
systemctl is-enabled buildkite-agent
systemctl is-active buildkite-agent
```

The expected worker results are `disabled` and `inactive`.

## Reboot sequence

1. Drain or pause the coordinator Buildkite agent.
2. Reboot the worker first.
3. Verify its kernel, GPUs, HCAs, Docker, model cache, and rails.
4. Reboot the coordinator.
5. Confirm the coordinator boots the pinned kernel and the agent reconnects.
   Its per-job gate must still wait until the worker lease and readiness checks
   both pass.
6. Trigger a trusted manual XGMI/RDMA build before returning the pair to normal
   service.

## Kernel and DKMS updates

The `6.8.0-137-generic` update caused an amdgpu/PeerDirect regression on this
cluster. Both hosts therefore boot the exact validated
`6.8.0-134-generic` GRUB entry.

`kernel/pin-kernel.sh` also marks every installed image, modules, headers, and
tools package for the selected kernel as manually installed. This prevents
APT autoremove from deleting the rollback target while allowing unrelated
security updates to continue.

Do not move the production pair to a new kernel merely because a DKMS update
completed. Validate the candidate kernel on a drained host, including amdgpu,
PeerDirect, all HCAs, GPU-memory RDMA, XGMI, and both live MoRI RDMA modes. Keep
the known-good kernel installed so rollback remains possible.

## Buildkite job resources

Exclusive Router jobs declare
`resources: {nodes: 1, gpus_per_node: 2, exclusive: true}`. The uploader
passes the node count as `AMD_CI_NODES`; test authors do not set this environment
variable. The exclusive hook and helpers accept numeric node counts:

- `1`: lock/check the coordinator only; no worker SSH or RDMA readiness check.
- `2`: lock/check both hosts, including the RDMA fabric.
- No declaration/argument: retain the original two-host exclusive behavior.

Empty, nonnumeric and unsupported counts fail before allocation. This stage
still locks entire hosts; GPU counts become allocation requests only when the
separate shared admission path is enabled. No fairness queue is introduced.

The earlier unmerged `single/pair` declaration is removed. Read-only inspection
found it in the installed Router hook/helper chain, but not in upstream job
YAML, host/service configuration or active process overrides. Historical manual
qualification invocations are not a maintained consumer interface.

Upgrade the hook and all five Router helpers as one compatible set. Quiesce only
Router admission and wait for its bootstraps to exit; use the real host leases
and preserve their inodes. Do not mix the old string-argument hook with new
numeric helpers. Back up and roll back the whole set on failure. Preserve SMG
services, preclaims, recovery and configuration. No deployment is performed by
this source change. Old undeclared YAML remains two-host exclusive; deploy the
numeric hook before relying on single-host admission. Deploy and qualify shared
admission (#11) before merging clients that declare shared resources. A resource
declaration defaults to sharing; `exclusive: true` selects this whole-host path.
Older hooks ignore AMD_CI_NODES and continue reserving both hosts.

CPU regression checks (Linux, temporary locks and mocked hardware):

```bash
python3 -m unittest discover -s tests -p test_host_scope.py
```
