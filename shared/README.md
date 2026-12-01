# Shared GPU admission (opt-in)

Single-host functional jobs can share GPUs. Existing paired RDMA and performance
lanes stay exclusive. Nothing installs or enables this path automatically.

Admission knows GPU count, inventory, owner and container client; it does not
inspect test names or repository test paths. Callers select compatible workloads
and declare a positive count. Inventory sets the capacity limit. The initial
Router xGMI and SMG chat consumers are rollout choices, not allocator restrictions.

```text
Buildkite bootstrap -> pre-command -> lease -> Docker plugin
Actions service     -> lease -> Listener --once -> container hook
                       |
          host lock SH + selected GPU locks EX
          legacy whole-host jobs take host lock EX
```

## Contract

`gpu_lease.py` is the only allocator. A root-owned inventory names individual
render devices and sysfs VRAM counters. Allocation never holds partial grants
while waiting. Containers receive `/dev/kfd`, only granted render nodes,
proportional CPU/RAM limits and private IPC/PID/network namespaces. Tests use
runtime-local device numbers. Runner names and workspaces must be unique.

All clients use the same host lock and inventory. Claims live under
`<host_lock>.claims`. Normal completion removes only job-labelled containers,
waits for the allocated GPU counters to return to measured idle baselines, then
removes claims. Cleanup uses `com.buildkite.job-id` for the Docker plugin and
`amd-ci-lease` for Actions. Buildkite also requires its pre-exit receipt before
bootstrap termination. PID disappearance or low VRAM alone is insufficient.

Missing telemetry, failed cleanup, interrupted bootstrap or supervisor SIGKILL
retains claims for operator inspection. There is no GPU reset or stale-claim
reaper. This is cooperative scheduling for trusted CI, not a security boundary
against jobs with Docker access. Fair queueing, multi-node sharing and shared
performance measurements are outside this change.

## Upgrade compatibility

Merge host-scope support first. Existing callers keep the same exclusive lock,
CLI and `single`/`pair` meanings; omitted scope still means `pair`. Shared jobs
use a separate queue or registration, so upgrading the code does not opt existing
jobs into sharing. GPU counts come from callers and the inventory, not test names.

Mixed holder versions are not sufficient for shared admission: every exclusive
entry point must reject shared claims before any shared caller is enabled.
Disabling shared callers is safe; reverting holders to the host-scope-only version
requires draining shared work and resolving all claims first. Keep claim guards
until then, including on independently deployed SMG admission.

## Independent rollout stages

1. Deploy host-scope support (#12) without changing SMG. Old Router callers keep
   paired admission; the scope-declaring Router change can merge independently.
2. Qualify the compatibility patch against each host's **active service source**,
   not an old directory still on disk. Use the package's native systemd/memory
   probe and retain exact-source receipts. Preserve terminal recovery records.
3. Install shared infrastructure in an inactive versioned directory first.
   Wire shared admission only after those host prerequisites pass.
   Do not create/activate shared runner services or change consumer flags during
   this stage. Existing exclusive callers keep their current interfaces.
4. Router and SMG may merge and enable independently. Keep `ROCM_SHARED_GPUS=0`
   and `SMG_AMD_SHARED_GPUS=false` until each consumer is separately qualified.
   A consumer rollback disables its flag; it does not remove host claim guards.

Back up the exact installed files/configuration before each stage and record
source hashes, receipts and post-checks. For a live Router-only upgrade, update
its lease/readiness helpers before the hook, under the real host leases and with
no active Buildkite bootstrap; preserve SSH configuration, lock inodes and SMG
services. Do not use fresh-host bootstrap as an upgrade command. If the active
SMG service differs from the qualified source or is already failed, investigate
that state before switching it; an old candidate's receipt is not sufficient.

## Operator setup

Existing SMG runners are not migration targets. Preserve their registration,
labels, `.env`, services and job hooks; never run `stage-host-coordination.sh`
as a shared-GPU deployment step. That command is fresh-host bootstrap only.
The shared runner entry point rejects the existing SMG root (including symlink
aliases and subdirectories) and inherited job hooks or hook settings in `.env`.

Before enabling shared jobs, verify the installed SMG admission uses the same
host lock and rejects quarantined claims. If it does not, keep shared admission
disabled and coordinate a separate compatibility change with its owner; do not
overwrite it or bypass quarantine checks. Coexistence preserves mutual exclusion,
not identical queue latency: jobs still contend for the same physical GPUs.

**Deployed preclaim is not yet qualified.** The 2026-11-30 MI300 snapshot
acquires the exclusive host lock before starting `Runner.Listener --once`;
its job-start hook verifies that lease rather than acquiring another one.
Its holder does not check shared claims. Normal flock exclusion works, but
shared cleanup failure or supervisor SIGKILL can leave claims after releasing
the lock, which that holder ignores. Keep shared admission disabled on these
hosts. The repository holder tests do not establish deployed compatibility.

Do not replace that holder with this repository's bootstrap script: the deployed
lifecycle also owns recovery and verifies installed helper identity. A separate,
owner-coordinated change must preserve those contracts and reject claims before
starting the listener. The offline [compatibility patch](compat/README.md) covers the inspected holder;
it is not installed, and the patched package still needs its own qualification.

1. Arrange an idle rollout window without stopping other jobs. Inspect installed
   admission: some SMG
   deployments use a separate rollout package. **Every exclusive path must
   reject remaining `*.claim` files after obtaining the host lock**, as the
   holder scripts here do. Updating this repo does not update that package.
2. Install `shared/`, `buildkite/` and `github-actions/` under
   `/usr/local/lib/amd-ci`, root-owned and not writable by jobs. Create root-owned
   mode-0644 `/etc/amd-ci/gpu-pool.json` from the example. Inventory the actual
   render-node mappings, sysfs counters and idle baselines; budget CPU/RAM with
   host headroom. The example is not a machine inventory. Use local files and
   one operator-managed group for lock/claim access. Never unlink live locks.
3. Use separate runner names/workdirs and new registrations. Do not inherit
   whole-host reset/cleanup hooks, privileged mode or host networking. Existing
   registrations retain their legacy labels.

### Buildkite

Create queue `router_rocm_mi300_shared`. Install `shared-gpu-pre-command` and
`shared-gpu-pre-exit` as its agent `pre-command` and `pre-exit` hooks. Leave
paired-agent hooks alone. Jobs use Docker plugin **v5.14.0**, declare
`AMD_CI_GPU_COUNT`, and omit device, privilege, IPC and resource overrides.
The hook validates `BUILDKITE_PLUGINS` because plugin variables are applied only
when the plugin hook runs. The existing plugin receives the assigned devices
and limits; its `environment` list must include `AMD_CI_GPU_COUNT` and
`AMD_CI_GPU_LEASE_ID`.

The resource wait is bounded at six hours; callers must preserve a separate
test execution timeout. Inventory lease duration must cover image startup,
tests, artifacts and teardown (example: 90 minutes). Holder logs stay in the
temporary directory printed by the hook, including after quarantine.

### Actions

Register a dedicated `1-gpu-mi300x-shared` runner (or the configured alternative)
without legacy labels. Launch through `shared-gpu-runner.sh 1 /absolute/runner`
from a service with `KillMode=control-group`. It acquires before
`Runner.Listener run --once`, before the job container exists. Each restart
must repeat admission; allocation in a workflow step would be too late.

Set `AMD_CI_DOCKER_HOOK` to the built, operator-owned Docker hook from
[`actions/runner-container-hooks`](https://github.com/actions/runner-container-hooks/tree/d4731a43a2fe1a4d4f7ea24dc515a1a120a065c8),
commit `d4731a43a2fe1a4d4f7ea24dc515a1a120a065c8`. Build hooklib then docker using
their lockfiles. The adapter translates the runner's `jobContainer` field to
the delegate's `container` field and supplies options from the grant. The
delegate retains container/network creation, execution and cleanup. The adapter
gives it a lease-specific internal `RUNNER_NAME` for Docker labels, leaving the
real runner registration unchanged. The supervisor uses that same label to
remove owned networks if cancellation interrupts the hook's normal cleanup.

Jobs supply an image and `AMD_CI_GPU_COUNT`, without Docker options, ports or
user mounts. Inventory supplies `/models`. Docker actions and service containers
are rejected on this lane. An unassigned listener stops after 15 minutes.
Dedicated runner admission requires the entire lease plus cleanup to fit outside the existing
05:00–06:30 UTC Router reservation. Waiting listeners can reserve idle capacity;
a queue-aware dispatcher is outside this change. This is not the deployed
mixed SMG runner's calendar policy: that lifecycle also applies workload bounds
and Sunday PD deferral. Do not reuse mixed/PD/benchmark labels on this dedicated
functional runner or substitute it for the existing preclaim service.

## Qualification, quarantine and rollback

Before enabling caller flags, run one job from each CI concurrently. Check
disjoint devices, exact `torch.cuda.device_count()`, CPU/RAM limits and private
ports/workdirs. Cancel one; confirm the other survives. Check an exclusive job
waits and a killed supervisor's quarantine blocks exclusive admission. These
require a controlled maintenance window; CPU tests do not qualify live ROCm.

For quarantine: stop admission, obtain the exclusive host lock, inspect the
manifest, exact container label, processes and GPU telemetry. Clean only
confirmed owned leftovers. Remove only inspected claims/manifests after cleanup.
Do not clear claims based on an idle memory counter alone.

Rollback disables caller flags first, then drains shared services/registrations.
Keep claim guards until all quarantines are resolved; never delete lock files
or claims to force a queued job through.

## CPU tests

```bash
python3 -m unittest discover -s tests -p test_gpu_lease.py -v
./scripts/validate-repository.sh
./tests/test-ci-lease.sh
./tests/test-nightly-monitor.sh
```

Tests use real Linux locks/processes, temporary telemetry and a stub Docker CLI.
They allocate no GPUs and do not modify host admission.

To check the actual client argument/protocol boundary as well, put Node on PATH,
set `AMD_CI_TEST_DOCKER_PLUGIN` to a v5.14.0 plugin checkout and
`AMD_CI_TEST_ACTIONS_HOOK` to the pinned built Docker hook, then run:

```bash
python3 -m unittest discover -s tests -p test_container_clients.py -v
```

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
