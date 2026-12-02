# Managed SMG exclusive admission

This directory maintains the host-side SMG preclaim service. Infrastructure owns
its release, qualification and activation; neither the Router nor SMG workflow
PR needs to patch it. This is the existing **exclusive** admission path, not the
new shared runner. Shared workflows use `../shared-gpu-runner.sh` separately.

The four runtime files were imported from the active MI300 deployment captured
on December 1, 2026. `provenance.json` records their original hashes. The original
source repository could not be established. Calendar/registration policy,
terminal receipts, systemd cgroup recovery and the four-argument holder protocol
are retained. In particular, the existing MI300 registration IDs are preserved;
this package is not a generic bootstrap for arbitrary registrations.

The admission change is limited to checking `<host-lock>.claims/*.claim` after
taking the exclusive lock and before publishing `acquired`. A remaining claim
returns `quarantined`; no Listener starts, no foreign resource is cleaned, and
no claim is deleted. The boundary reads rejection before querying holder PID
identity, since a rejecting holder may already have exited. Successful admission
still requires the original PID, cgroup and lock proof.

## Build and test

From the infrastructure repository root, on Linux:

```bash
python3 -m unittest discover -s tests -p 'test_preclaim*.py' -v
mkdir -p /absolute/inactive-releases
python3 scripts/stage-preclaim.py /absolute/inactive-releases
```

The stager prints a content-addressed directory containing the four runtime files
and `release.json`. It never updates an existing directory or changes services,
hooks, profiles, registrations or qualification receipts. A failed stage without
`release.json` is incomplete and cannot be used. For host qualification, stage
as root in a root-owned directory with no group/world-writable ancestors.
Use a traversable path such as `/opt/amd-ci/preclaim-releases` (mode 0755), not
`/root`: the Listener child runs as `ghrunner` and must read this runtime.

CI runs these tests without a deployment snapshot or patch tool. Real Linux
flocks/processes cover legacy admission, claim refusal, same-lock recovery and
failed-recovery lock retention. OS/systemd boundaries are substituted for the
boundary and receipt tests; CI does not certify GPU cleanup or live service
activation.

## Infra deployment

This is an operator runbook, not an automatic rollout. Do not merge shared consumer declarations until infrastructure acceptance below
is complete.

1. Inspect each host's active service `ExecStart`, drop-ins, job hooks and
   protected profile. For the first migration, compare **all four** active
   runtime files with `provenance.json`; if they differ, reconcile the deployed
   changes here before proceeding. For subsequent upgrades, verify the installed
   `release.json` and review the delta from that managed version. Do not replace
   newer deployed code with an older capture. Record existing service health
   separately from upgrade results.
2. Stage this repository's release on each host. Verify `release.json` against
   the files. Retain the old package, profiles, hooks and service configuration
   for rollback. Never patch an active directory in place.
3. Qualify the exact staged package with its native probe. It acquires the real
   host lease itself; do not hold that lease in a parent process. A busy host or
   failed probe is not permission to stop another job. With `release` set to the
   printed root-owned directory and `receipts` to a new root-owned directory:

   ```bash
   nonce=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
   python3 -I "$release/lifecycle.py" probe --memory \
     --state "/run/smg-amd-ci/probe-$nonce/state.json" \
     --receipt "$receipts/qualification.json"
   ```

   This uses a fixed sleep payload, owner SIGKILL and read-only VRAM sampling;
   it does not start a Listener or GPU workload. Check its successful exit and
   receipt. The same `--memory` receipt satisfies both profile receipt fields.
   Receipts bind source hashes and boot ID: do not rewrite hashes or reuse a
   receipt from another host/boot.
4. At an idle window, pause only the affected admission service after its cycle
   has completed and its owned holder has released. Preserve the lock inode and
   terminal recovery records. Prepare a new protected profile referencing the
   new receipts, and change its service `ExecStart` to this release and profile.
   The started hook's `verify-started` command and its exact sudoers rule must
   point to the same release; retain the rest of the existing hook. Update the
   profile's started-hook hash. Retain the hook pathname, runner `.env`, labels,
   registration, cleanup scope and calendar. Validate sudoers with `visudo -cf`.
5. Under the real host lease, with admission paused, verify the prepared service,
   profile and hook form a consistent set; run
   `python3 -I "$release/lifecycle.py" check-installation --config "$profile"`.
   This checks identity/receipts, **not** a completed CI job. Release the lease,
   then resume the affected admission and verify a legacy job's startup,
   completion, retained terminal receipt and cleanup. On failure, stop new
   admission and inspect ownership; do not kill an unknown holder to roll back.

The service, hook and profile switch is a drained operation: do not let an old
cycle observe new configuration midway. Do not run fresh-host bootstrap, change
runner registration, replace lock files, or delete quarantine claims here.

## When consumers can enable

Infrastructure is ready for independent consumer rollout when every exclusive
entry rejects claims, inventories and shared queues/registrations are installed,
legacy SMG still completes normally, and shared canaries prove isolation and
cleanup. See [shared admission](../../shared/README.md) for the per-client and
paired GPU/NIC checks. Source tests or PR merge alone do not satisfy this gate.

After that, Router and SMG can independently merge jobs declaring `resources`.
Declarations default to sharing; `exclusive: true` keeps whole-host admission. Neither requires another host patch or
the other consumer's PR. Existing undeclared Router jobs remain two-host
exclusive; existing SMG exclusive registrations keep their current behavior.

Roll back a consumer by setting `exclusive: true` or reverting its declaration. Keep host claim guards installed.
Reverting the infrastructure guard itself requires draining **all** shared work
and resolving claims first; restoring old profiles or receipt hashes is not a
substitute for cleanup.
