# Existing SMG preclaim upgrade

The installed SMG lifecycle owns the legacy exclusive runner and its recovery.
It is separate from this repository. `scripts/stage-smg-guard.py` applies the
adjacent guard-only patch to the exact supported source hashes, into a new
immutable directory. It does not import or replace the lifecycle implementation,
change registrations, start services, or manufacture qualification receipts.
Unknown source versions fail before staging; review their actual entry first.

The patch opens the provisioned gate and host lock without creating either,
holds the gate while readers drain, rejects retained shared claims, and retains
both locks through the existing protected recovery. Waiter cancellation follows
owner identity. Missing coordination files fail explicitly. The boundary reads
an admission rejection before probing a holder that may already have exited.

## Upgrade and acceptance

1. Read the effective service `ExecStart`, profile, started/completed hooks and
   sudoers rule. Back up their exact bytes, permissions and source hashes. Do
   not substitute an older package or reset a failed service without inspecting
   its protected state. Preserve the runner registration and calendar policy.
2. During an idle window, provision the gate and common-group claims directory
   using [the shared setup](../../shared/README.md#persistent-lock-files-on-existing-hosts).
   Preserve lock inodes and existing tmpfiles rules. Keep shared admission inactive.
3. As root, run `python3 scripts/stage-smg-guard.py INSTALLED_PACKAGE RELEASE_PARENT`.
   Both arguments are operator-controlled directories. The output is an inactive
   release path. Test that a shared reader blocks exclusive acquisition, an
   exclusive waiter blocks later shared admission, cancellation releases its gate,
   and retained claims reject without deleting anything.
4. Run the staged lifecycle's native `probe --memory` on each host, using a fresh
   `/run/smg-amd-ci/probe-<32hex>/state.json` and a new root-owned receipt directory.
   This probe takes the real host lease itself; do not wrap it in another holder.
   Verify owner SIGKILL, retained lock through cleanup, independent holder exit,
   and all eight GPU memory samples. A failed probe authorizes no activation.
5. With production work drained, copy the existing profile to a new version,
   changing only the exact-source receipt paths and the changed started-hook
   hash. Update service, started-hook and sudoers paths coherently to the staged
   lifecycle and profile. Validate sudoers, profile/source/boot receipts and
   systemd units before restarting admission. Keep backups and old packages.
6. Accept the actual legacy entry before activating shared inventories. Then
   verify both consumer orders: old Router + new SMG, new Router + old SMG,
   both new; test concurrent GPU work, cancellation in either direction,
   retained-claim refusal and final resource drain. Private candidate tests alone
   do not prove deployed hook paths or scheduler registration.

Shared Actions also needs dedicated registered runners with the labels expected
by its consumer, native container hooks and separate workspaces; installation
without those registrations is incomplete. Buildkite needs concurrent agents
on the existing queue to run concurrent jobs. Check these operational entry
points before declaring that consumers can merge independently.

Rollback disables shared callers first and drains their work. Keep gate/claim
protection until all retained claims are resolved. Do not restore an unguarded
legacy holder while shared work or quarantine remains. Qualification receipts
bind source and boot identity; never edit their contents to force acceptance.
