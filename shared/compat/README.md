# SMG preclaim compatibility patch

The MI300 installation inspected on December 1 uses an independently deployed
package at `/usr/local/lib/smg-amd-ci-rollout-20261109`. It is not this repository's
fresh-host bootstrap holder, nor code run by an SMG workflow step. This directory
tracks a narrow compatibility patch; it does not install or replace that package.
The package's original source repository has not been established.

`smg-preclaim-quarantine.patch` targets `amd-ci-hold-host-lease` with SHA256
`629c98f0967d28a6ec5d509c60822497099754531140cf2dc60638541588cd01`.
It also targets `linux_boundary.py` SHA256
`ded2ba0c3f71fba56d88259652e5c6b2b38a30bbf163d5ad37893563bedb5df0`.
The current terminal-receipt deployment also supports boundary SHA256
`fb83a002ac4a9e52d902461f165cb07c393c536eb7d827430c7abdfa9531550f`.
Its lifecycle/cgroup fixes must be preserved; never replace it with the older
package. Resolve the active service ExecStart before selecting the source copy.
Apply only to an offline copy of those exact revisions. On a different revision,
review the actual lifecycle again rather than forcing the patch.

The check runs after exclusive flock acquisition and before publishing
`acquired`. Remaining `<lock>.claims/*.claim` files return `quarantined`/exit 1,
without starting a Listener, deleting claims or calling SMG recovery on another
owner's resources. The boundary reads rejection status before the holder identity, since a rejecting
holder may already have exited. An `acquired` status still requires the original
PID/cgroup/lock proof.
A claim created during lock wait is also caught. A rejected cycle has not spawned
a payload, so the existing prior-cycle check permits a later clean admission.

Successful admission keeps the same four-argument protocol and optional protected
recovery mode. Owner death still invokes recovery under the original FD9; failed
recovery still retains that lock. Calendar, registration, job-start verification,
cleanup ownership and systemd settings are unchanged.

## Offline validation

Supply the read-only deployment snapshot, not the production directory:

```bash
AMD_CI_TEST_PRECLAIM_SOURCE=/absolute/deployment-snapshot \
  python3 -m unittest discover -s tests -p test_preclaim_compat.py -v
```

Tests verify the source hash, apply the patch in a temporary directory, and use
real Linux locks/processes. They also check refusal after holder exit and rejection
of old qualification receipts using the actual validators with substituted OS/I/O
boundaries. Recovery is a stub that checks the original lock is
still held; this is not systemd or GPU recovery qualification. The tests are
opt-in because the independently deployed source is not vendored here.

Before any activation, the owner must qualify the patched package through its
existing exact-source Linux and memory checks. Changing the holder changes
`source_hashes()` and invalidates old qualification receipts by design. Preserve
that refusal: do not edit receipt hashes to make old evidence appear current.
Neither this patch nor a workflow change enables shared admission. Keep existing
SMG registrations, labels, services and hooks untouched until coordinated rollout.
Disable shared clients and resolve their claims before reverting the guard.
