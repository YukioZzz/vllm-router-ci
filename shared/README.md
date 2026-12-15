# Shared GPU admission

Functional jobs can request GPUs on one host or on both hosts. Existing callers
without resource declarations remain exclusive. Declared resources default to
sharing; `exclusive: true` selects whole-host admission. Performance lanes stay exclusive.
Nothing installs or enables this path automatically.

Admission knows GPU count, inventory, owner and container client; it does not
inspect test names or repository test paths. Callers select compatible workloads
and declare a positive count. Inventory sets the capacity limit. The initial
Router xGMI and SMG chat consumers are rollout choices, not allocator restrictions.

```text
Buildkite bootstrap -> pre-command -> lease -> Docker plugin
Actions Listener    -> prepare_job -> lease -> native container hook
                       |
          host lock SH + selected GPU locks EX
          legacy whole-host jobs take host lock EX
```

## Contract

`gpu_lease.py` remains the GPU allocator; the paired coordinator reuses it on
each host. A root-owned inventory names individual
render devices and sysfs VRAM counters. Allocation never holds partial grants
while waiting. Containers receive `/dev/kfd`, only granted render nodes,
proportional CPU/RAM limits and private IPC/PID namespaces. Single-host jobs
also use private networking; the RDMA adapter uses host networking with a
reserved port block and one exclusively leased NIC per node. Tests use
runtime-local device numbers. Runner names and workspaces must be unique.

All updated clients use the same host lock, `<host_lock>.gate` and inventory.
An exclusive waiter holds the gate while existing shared leases drain. Shared
allocation briefly passes the gate before taking the host lock. This prevents
new shared leases from bypassing that waiter; it is not FIFO scheduling.
Paired exclusive jobs acquire A then B and retain A while B drains; all paired
callers must use that order. Cancellation releases both gates with their holders.
Create the gate on both hosts with the same ownership/access as the host lock
before switching holders, including reboot persistence as described below.
Holders open these pre-provisioned files without creating them; a missing file
fails admission. Never replace either inode while clients are active. Claims live under
`<host_lock>.claims`. Normal completion removes only job-labelled containers,
waits for the allocated GPU counters to return to measured idle baselines, then
removes claims. Cleanup uses `com.buildkite.job-id` for the Docker plugin and
`amd-ci-lease` for Actions. Buildkite also requires its pre-exit receipt before
confirming bootstrap termination. PID disappearance or low VRAM alone is insufficient.

Missing telemetry, failed cleanup, interrupted bootstrap or supervisor SIGKILL
retains claims for operator inspection. There is no GPU reset or stale-claim
reaper. This is cooperative scheduling for trusted CI, not a security boundary
against jobs with Docker access. Fair queueing and shared performance
measurements are outside this change.

## Upgrade compatibility

Merge host-scope support first. Existing callers keep the same exclusive lock,
numeric node-count protocol; omitted declarations still reserve both hosts. Shared jobs
use resource declarations on both CI systems. Installing the code alone does
not opt any job into sharing. GPU counts come from callers and the inventory.

Mixed holder versions are not sufficient for shared admission: every exclusive
entry point must reject shared claims before any shared caller is enabled.
Disabling shared callers is safe; reverting holders to the host-scope-only version
requires draining shared work and resolving all claims first. Keep claim guards
until then, including on independently deployed SMG admission.

## Independent rollout stages

1. Deploy host-scope support (#12) without changing SMG. Old Router callers keep
   paired admission; the scope-declaring Router change can merge independently.
2. Qualify the deployed SMG exclusive preclaim using the
   [exact-source upgrade](../docs/upgrades/smg-preclaim-gate.md). Its lifecycle
   implementation stays external to this repository. Every exclusive entry and
   recovery path must reject retained claims and participate in the admission
   gate before shared work is activated. Preserve terminal recovery records.
3. Install shared infrastructure in an inactive versioned directory first.
   Wire shared admission only after those host prerequisites pass.
   Do not activate shared runner services before qualification. Existing exclusive callers keep their current interfaces.
4. After infra deployment acceptance, Router and SMG may merge independently.
   Resource declarations select sharing without a separate environment toggle.
   To roll back a consumer, set `exclusive: true` or revert its declaration;
   do not remove host claim guards.

Back up the exact installed files/configuration before each stage and record
source hashes, receipts and post-checks. For a live Router-only upgrade, update
its lease/readiness helpers before the hook, under the real host leases and with
no active Buildkite bootstrap; preserve SSH configuration, lock inodes and SMG
services. Do not use fresh-host bootstrap as an upgrade command. If the active
SMG service differs from the qualified source or is already failed, investigate
that state before switching it; an old candidate's receipt is not sufficient.

## Operator setup

Never repurpose the legacy SMG work root or inherit its job hooks. The container
entry rejects that root, its aliases and subdirectories. Keep the guarded preclaim
and recovery lifecycle for host jobs. Do not use fresh-host bootstrap on a live
installation.

Before enabling shared jobs, qualify claim rejection and the admission gate in
**every** exclusive entry, including deployed SMG preclaim/recovery. This PR
updates the repository holders, not the separately deployed SMG lifecycle.
That lifecycle takes the exclusive lock before Listener startup; its job-start
hook verifies the same lease. Do not substitute fresh-host bootstrap for it.
Unqualified production preclaim remains a deployment blocker even after merge.

Coexistence preserves mutual exclusion, not identical queue latency: jobs still
contend for the same physical GPUs. After host acceptance, Router and SMG can
opt in independently without further patches to the old exclusive entry.

1. Arrange an idle rollout window without stopping other jobs. Inspect active
   service sources and qualify the separate preclaim change on both hosts.
   Every exclusive path must reject remaining claims after obtaining the host
   lock. Repository merge alone does not update running services.
2. Install `shared/`, `buildkite/` and `github-actions/` under
   `/usr/local/lib/amd-ci`, root-owned and not writable by jobs. Create root-owned
   mode-0644 `/etc/amd-ci/gpu-pool.json` from the example. Inventory the actual
   render-node mappings, sysfs counters and idle baselines; budget CPU/RAM with
   host headroom. The example is not a machine inventory. Use local files and
   one operator-managed group for lock/claim access. Never unlink live locks.
3. Use separate runner names and workdirs. Drain incompatible listeners before
   moving labels. Never route a shared request to a listener without the hook.

### Persistent lock files on existing hosts

Before switching holders, update `/etc/tmpfiles.d/amd-ci-gpu-lock.conf` on
**both** hosts as root. Preserve the existing host-lock entry and add the gate
with the same owner/access. For the standard root-owned lock this is:

```text
f /run/lock/amd-ci-gpu.lock      0666 root root -
f /run/lock/amd-ci-gpu.lock.gate 0666 root root -
```

During the drained upgrade, run
`systemd-tmpfiles --create /etc/tmpfiles.d/amd-ci-gpu-lock.conf` and verify both
files are root-owned and accessible to both CI users. Do not unlink or replace
existing lock files. If a previous holder created a user-owned gate, correct
its owner/access in place while drained. `/run` is volatile: verify recreation
after reboot before resuming admission. Do not use fresh-host staging for this
upgrade. Opening a user-created file with `O_CREAT` in a sticky directory can
fail for another CI user under `fs.protected_regular`; runtime holders therefore
open these two files read-only without `O_CREAT` (Linux flock supports this).

Pre-provision `<host_lock>.claims` as well: root-owned, mode `2770`, with a
common operator-managed group containing both CI users. For a group named
`amd-ci`, add this entry to the same tmpfiles configuration:

```text
d /run/lock/amd-ci-gpu.lock.claims 2770 root amd-ci -
```

Create the group and arrange membership before running tmpfiles; restart the
affected services during the drained upgrade so their effective groups include
it. The setgid directory and holders' `0007` umask let either CI user access
dynamic GPU/NIC locks created by the other. Do not rely on the first job's
`mkdir` to provision this shared directory. Check existing lock-file group and
access in place while drained; do not remove claims or replace lock inodes.

### Buildkite

Use the existing `router_rocm_mi300_2` queue for both modes. Install `buildkite/pre-command`
and `buildkite/pre-exit` together. The entrypoint reads `AMD_CI_NODES`,
`AMD_CI_GPU_COUNT`, and `AMD_CI_EXCLUSIVE` (`true`/`false`); the uploader derives
these from job resources. A GPU count defaults to sharing, while legacy jobs
without it remain exclusive. Empty/invalid fields and supplied lease outputs fail
before admission. The exclusive branch reuses the host lease/readiness helpers;
the shared branch sources `shared-gpu-pre-command` to preserve exported grant and
Docker settings. Completion is a no-op without a shared grant.

Install the complete shared release under `/usr/local/lib/amd-ci` before switching
hooks. Drain existing bootstraps, back up and inspect all active hooks; reconcile
any extra cleanup hooks rather than overwriting them. Never retain unscoped
whole-host cleanup for a shared job. Roll out pre-command/pre-exit as one set.
Set the deployed agent's `cancel-grace-period=60` (as in
`coordinator-agent.cfg`) during the drained upgrade and verify its effective
configuration. The lease supervisor allows the same 60 seconds for bootstrap
shutdown before checking pre-exit's receipt; node holders allow that interval
before their own deadline. Missing receipts still quarantine claims. Qualify
cancellation through a real agent/plugin, not just by signalling the supervisor.
Use `%spawn` in the agent name before increasing `spawn`, so concurrent agents
have distinct checkout directories under the existing build path. Verify the
registered names; setting `spawn` alone does not make a fixed name unique.
Keep the current agent count during installation. After isolation/cancellation
acceptance, provision at least two concurrent agent slots on this same queue,
with distinct agent identities and checkout directories; `spawn=1` serializes
Router jobs even when GPU leases could coexist. Increasing slots is an explicit
operator action, not an automatic installer change or a fairness guarantee.

Single-host shared jobs use Docker plugin **v5.14.0** and omit device, privilege,
IPC and resource overrides. The adapter validates `BUILDKITE_PLUGINS` before
exporting assigned devices and limits; include `AMD_CI_GPU_COUNT` and
`AMD_CI_GPU_LEASE_ID` in the plugin environment. Exclusive presets retain their
existing container settings. Raw-host paired jobs have no Docker plugin.

The resource wait is bounded at six hours; callers must preserve a separate
test execution timeout. Inventory lease duration must cover image startup,
tests, artifacts and teardown (example: 90 minutes). Holder logs stay in the
temporary directory printed by the hook, including after quarantine.

### Two-host Buildkite jobs

A job declares `resources: {nodes: 2, gpus_per_node: 1}` in the Router pipeline.
The uploader passes `AMD_CI_NODES=2`, `AMD_CI_GPU_COUNT=1` and
`AMD_CI_EXCLUSIVE=false` to the same queue. The unified hook selects the paired
supervisor. No Docker plugin is used; the harness consumes both node grants.
`exclusive: true` selects the existing two-host lock instead. The current cluster
supports one or two nodes, not arbitrary N.

`job_lease.py` starts `node_lease.py` locally and over SSH, using the **same
immutable release path on both hosts**. `/etc/amd-ci/job-pool.json` (see example)
is root-owned and names the worker SSH alias; jobs cannot choose their own host
inventory. Both GPU inventories and their parent directories must be root-owned
and not group/world writable. Each host must have a distinct `/etc/machine-id`.

Each GPU inventory also needs operator-qualified `rdma_slots`, for example:

```json
"rdma_slots": [
  {"nic": "mlx5_0", "uverbs": "/dev/infiniband/uverbs0",
   "interface": "eth2", "address": "192.168.200.1", "port_base": 15000}
]
```

This is a schema example, not a usable machine inventory. Inventory the real
NIC/uverbs/interface/address mapping on each host. In `job-pool.json`, declare
`rdma_pairs` as `[coordinator NIC, worker NIC]` pairs, for example
`[["mlx5_0", "mlx5_0"], ["mlx5_1", "mlx5_1"]`. Qualify RDMA transfers for each
declared pair; equal interface names alone do not establish connectivity. Different
names are allowed. Missing pair declarations fail admission rather than assuming
that every slot can reach every other slot. Existing inventories must add these
pairs before upgrading the shared coordinator; undeclared exclusive jobs are unaffected.

The coordinator requests both endpoints of one qualified pair and tries another
pair when either endpoint is busy, releasing partial grants first. This supports
separate fabric links without racing into an incompatible cross-link selection.
Each slot reserves its NIC and 32 consecutive TCP/UDP ports;
port blocks must not overlap each other or other host services/ephemeral ports.
GPU and NIC affinity/performance are not inferred from their numeric IDs. A job
uses one slot per node regardless of its GPU count. Another RDMA job needs a
second free NIC slot; single-host jobs can use the remaining GPUs without a NIC.

Admission prepares both hosts, activates both, then publishes the job manifest.
If the second host is busy, it releases the first before retrying. There is no
FIFO, priority adjustment or fairness promise. Losing an active channel, missing
the bootstrap completion receipt, failed Docker cleanup or non-idle GPU telemetry
retains claims. The other node is also stopped; nothing automatically clears
quarantine. NIC claims share the existing `.claims` directory, so legacy
exclusive holders must honor them as well as GPU claims.

The RDMA harness consumes `AMD_CI_JOB_LEASE` through `rdma_environment.py`. The
adapter verifies both live holders and supplies per-node devices, NICs, ports,
cache paths, unique container names and cleanup labels. It does not grant
`--privileged`, host IPC or all render/NIC devices. The local evaluation container
uses 1 CPU and 2 GiB **from** the coordinator grant, leaving the rest for prefill;
budget host-side router/agent overhead separately. Both per-node lease lifetimes
must cover the job budget; the coordinator rejects a shorter node budget.

### Listener ports and network scope

Shared single-host Buildkite and Actions jobs use private container networks;
the adapters reject host networking and published ports. API and metrics defaults
may be reused in different containers. Tests launching multiple servers inside
one container still need distinct ports, using their existing port helpers.

Paired RDMA jobs use host networking. All fixed listeners, including Router
Prometheus metrics, must consume their lease's port block. The current adapter
uses offsets 0 (engine HTTP), 1 (Router HTTP), 2 (proxy ping), 3 (handshake),
4 (notification), and 5 (Router metrics). Some roles do not use every offset.
Future host-network harnesses must enumerate all listeners and consume the same
lease mechanism rather than independently scanning for free host ports. A probe
that closes a socket before startup is not a reservation. This remains cooperative
CI isolation; unrelated host services must be excluded when provisioning blocks.

Do not submit paired shared jobs until real-device qualification covers scoped
GPU/NIC visibility, dynamic ports, read/write transfer, concurrent jobs and
cancellation/SSH loss. CPU process tests prove admission/rollback, not ROCm or
RDMA device isolation. Activating this path must not replace existing SMG
registrations, preclaims, recovery handlers, lock files or active service code.
Use the compatibility rollout stages above, including current-source SMG guards.

### Actions

Route SMG container jobs to `mi300x` on hook-enabled stock runners. The label
selects a pool, never a GPU count. Before switching workflows:

1. Drain incompatible listeners and remove overlapping routes. Verify that every
   eligible host can run the largest exclusive job in the pool.
2. Register the container listeners with `mi300x` and the previous labels
   (`1-gpu-mi300x`, `4-gpu-mi300x`, `8-gpu-mi300x` or configured overrides).
   Aliases must reach the same guarded listeners. Keep them for queued jobs,
   older refs and rollback. Never move labels to an unguarded listener.
3. Check both routes with a canary. An old undeclared job must obtain the host
   lock. A declared job must see exactly its requested devices. Only retire
   aliases after old callers and overrides are gone.

Use `shared-gpu-runner.sh 8 /absolute/runner` on an eight-GPU host. The number
caps shared requests, not exclusive grants. Use separate work
roots and a service per concurrent listener. Run once per job with
`KillMode=control-group` and wait for the supervisor to finish before restarting
(e.g. `ExitType=cgroup` on supported systemd versions). An idle listener holds no
GPUs. The grant travels in hook state.

A job without a job container skips `prepare_job`, even if a step runs Docker.
Route it explicitly to a host-only label (e.g. `mi300x-host-exclusive`) on the
guarded exclusive lifecycle. Never put that label on the container listener,
which requires job containers. Requalify registration changes with the lifecycle
owner before starting any ID-pinned service.

Set `AMD_CI_DOCKER_HOOK` to the built, operator-owned Docker hook from
[`actions/runner-container-hooks`](https://github.com/actions/runner-container-hooks/tree/d4731a43a2fe1a4d4f7ea24dc515a1a120a065c8),
commit `d4731a43a2fe1a4d4f7ea24dc515a1a120a065c8`. Build hooklib then docker using
their lockfiles. Runner 2.338.2 sends `args.container`. Put the node and GPU
counts in `container.env` so they reach `prepare_job` before the first step.
The adapter also accepts `jobContainer`, removes the Linux runner's default
Docker socket mount and supplies options from the grant. The
delegate retains container/network creation, execution and cleanup. The adapter
gives it a lease-specific internal `RUNNER_NAME` for Docker labels, leaving the
real runner registration unchanged. The supervisor uses that same label to
remove owned networks if cancellation interrupts the hook's normal cleanup.

The native Docker hook prunes networks during both preparation and cleanup.
Docker rejects concurrent prunes even with different lease labels. Install
`github-actions/bin/docker` executable alongside the hook. Only the delegate
uses this wrapper, which passes arguments through to `/usr/bin/docker`. All
listeners on a host must use the same installed copy. The wrapper locks its
own inode for prune only (up to 60 seconds to acquire). Image pulls and job
steps stay concurrent. Drain listeners before switching releases or removing
a temporary service PATH override.

Admission happens in `prepare_job`, before Docker creates the container.

- Shared requests carry both `AMD_CI_NODES=1` and `AMD_CI_GPU_COUNT=N` in
  `container.env`. Supply just an image. Inventory provides devices and `/models`.
- Undeclared jobs and `exclusive: true` omit both fields. They retain trusted
  legacy Docker options under the whole-host lock. Partial requests fail closed.
  The writer closes admission while readers drain. Retained claims or busy
  devices after drain block startup.
- Do not use service containers, Docker actions or user mount lists. Only run
  trusted workflows. A label or an environment variable is not a security boundary.

Admission can wait up to six hours within the workflow timeout. Shared leases
must fit outside 05:00–06:30 UTC. Exclusive leases also avoid Sunday
07:00–22:35 UTC and budget six hours plus 30 minutes for setup, cleanup and margin.
The holder tracks the Worker and logs its path before waiting. After Worker exit
it cleans lease-labelled resources and checks VRAM. Missing completion or failed
cleanup quarantines claims.

## Qualification, quarantine and rollback

Before merging shared consumer declarations, run one job from each CI concurrently. Check
disjoint devices, exact `torch.cuda.device_count()`, CPU/RAM limits and private
ports/workdirs. Cancel one; confirm the other survives. Check an exclusive job
waits and a killed supervisor's quarantine blocks exclusive admission. These
require a controlled maintenance window; CPU tests do not qualify live ROCm.

For quarantine: stop admission, obtain the exclusive host lock, inspect the
manifest, exact container label, processes and GPU telemetry. Clean only
confirmed owned leftovers. Remove only inspected claims/manifests after cleanup.
Do not clear claims based on an idle memory counter alone.

For caller rollback, set `exclusive: true` or remove the declaration. Keep the
container listener running. Drain jobs before rolling back the hook itself.

Keep claim guards until all quarantines are resolved; never delete lock files
or claims to force a queued job through.

## CPU tests

```bash
python3 -m unittest discover -s tests -p test_gpu_lease.py -v
python3 -m unittest discover -s tests -p test_job_lease.py -v
./scripts/validate-repository.sh
./tests/test-ci-lease.sh
./tests/test-nightly-monitor.sh
```

Tests use real Linux locks/processes, temporary telemetry and a stub Docker CLI.
They allocate no GPUs and do not modify host admission.

To check the actual client argument/protocol boundary as well, put Node on PATH,
optionally set `AMD_CI_TEST_BUILDKITE_AGENT` to the native agent binary,
set `AMD_CI_TEST_DOCKER_PLUGIN` to a v5.14.0 plugin checkout and
`AMD_CI_TEST_ACTIONS_HOOK` to the pinned built Docker hook, then run:

```bash
python3 -m unittest discover -s tests -p test_container_clients.py -v
```

The failure-cleanup case runs in CPU CI with a synchronous bootstrap fixture;
the optional native agent case checks its real export/pre-exit behavior.
These tests execute the unmodified clients with a stub Docker CLI; they still
do not replace the live concurrent-container canary.

To check a deployed exclusive holder without touching production admission,
copy its source read-only and run the two holder contract tests on Linux:

```bash
AMD_CI_TEST_EXCLUSIVE_HOLDER=/absolute/snapshot/amd-ci-hold-host-lease \
  python3 -m unittest discover -s tests -p test_gpu_lease.py -k test_exclusive_holder -v
```

The holder must support `--lock-path`; these tests use temporary paths and do
not start its runner/recovery service. A passing result covers mutual exclusion
and claim rejection only, not the full deployed lifecycle or GPU cleanup.
