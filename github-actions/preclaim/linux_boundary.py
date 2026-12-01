"""Standard systemd boundary for the existing holder and one finite payload.

No queue API, new resource lock, GPU operation or general-purpose command runner.
Qualification uses only a fixed sleep payload and a deliberately killed owner.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid
from pathlib import Path

import lifecycle as life


def command(args, timeout=30, *, allow_missing=False):
    result = subprocess.run(
        args, check=False, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode and not allow_missing:
        raise life.Denied(
            f"{args[0]} failed ({result.returncode}): {result.stderr[:300]}"
        )
    return result


def observe_lease_clock(last_unlocked, held_seen, stamp, held):
    # stamp is captured BEFORE checking FD9. Never advance on errors/unknown,
    # and freeze permanently once this actual OFD has an exclusive flock.
    if held is True:
        return last_unlocked, True
    if held is False and not held_seen:
        return stamp, False
    return last_unlocked, held_seen


def unit_properties(unit):
    result = command(
        [
            "systemctl",
            "show",
            unit,
            "--property=LoadState,ActiveState,SubState,ControlGroup,MainPID,ExecMainStatus",
        ],
        allow_missing=True,
    )
    fields = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if result.returncode and fields.get("LoadState") != "not-found":
        raise life.Denied("systemd unit state unavailable")
    if "LoadState" not in fields:
        raise life.Denied("systemd omitted unit identity")
    return fields


def cgroup_empty(cgroup):
    if not re.fullmatch(r"/system.slice/smg-amd-ci-job-[0-9a-f]{32}\.service", cgroup):
        raise life.Denied("unknown payload cgroup")
    root = Path("/sys/fs/cgroup") / cgroup.lstrip("/")
    # cgroup.procs is non-recursive. Include every nested cgroup and recheck
    # after stop; a child subgroup is not proof of quiescence by itself.
    try:
        return not root.exists() or all(
            not path.read_text().strip() for path in root.rglob("cgroup.procs")
        )
    except FileNotFoundError:
        # systemd may remove an empty subgroup between enumeration and read.
        # Require a fresh observation rather than accepting a partial scan.
        return False


def drain_owner_helpers(state, until):
    """After supervisor death, reap only its explicitly bound control unit."""
    if life.owner_alive(state):
        return
    unit, expected = state.get("owner_unit", ""), state.get("owner_cgroup", "")
    allowed = re.fullmatch(
        r"actions\.runner\.smg-project-smg\.[A-Za-z0-9_.-]+\.service", unit
    ) or re.fullmatch(r"smg-amd-ci-probe-owner-[0-9a-f]{32}\.service", unit)
    if not allowed or expected != "/system.slice/" + unit:
        raise life.Denied("unknown supervisor control-unit ownership")
    props = unit_properties(unit)
    if props.get("ControlGroup", "") not in ("", expected) or int(
        props.get("MainPID", "0")
    ) not in (0, state["owner_pid"]):
        raise life.Denied("supervisor unit now belongs to another owner")
    root = Path("/sys/fs/cgroup") / expected.lstrip("/")

    def empty():
        try:
            root.stat()
        except FileNotFoundError:
            return True
        try:
            return all(
                not path.read_text().strip() for path in root.rglob("cgroup.procs")
            )
        except FileNotFoundError:
            # A collected unit can disappear between enumeration and read.
            # Only the whole recorded root disappearing proves empty here;
            # a vanished child under a surviving root requires another scan.
            try:
                root.stat()
            except FileNotFoundError:
                return True
            return False

    if not empty():
        command(
            ["systemctl", "kill", "--kill-who=all", "--signal=SIGKILL", unit],
            timeout=max(0.1, min(5, until - time.monotonic())),
            allow_missing=True,
        )
    while not empty() and time.monotonic() < until:
        time.sleep(0.1)
    if not empty():
        raise life.Denied("owned supervisor helper processes remain")


def stop_owned_unit(state, until):
    unit, expected = state["child_unit"], state["child_cgroup"]
    if expected != "/system.slice/" + unit:
        raise life.Denied("payload unit/cgroup mismatch")
    props = unit_properties(unit)
    if props.get("ControlGroup", "") not in ("", expected):
        raise life.Denied("systemd changed payload cgroup identity")
    if props["LoadState"] == "not-found":
        if not state.get("unit_observed"):
            raise life.Denied(
                "unit submission not settled; retain lease for explicit recovery"
            )
        if not cgroup_empty(expected):
            raise life.Denied("collected unit still has live cgroup")
        return
    if props["LoadState"] != "loaded":
        raise life.Denied("unknown payload unit load state")
    command(
        ["systemctl", "stop", "--no-block", unit],
        timeout=max(0.1, min(10, until - time.monotonic())),
    )
    grace = min(until, time.monotonic() + 5)
    while not cgroup_empty(expected) and time.monotonic() < grace:
        time.sleep(0.1)
    if not cgroup_empty(expected):
        # Only the unique root-created unit, never a host-wide process scan/kill.
        killed = command(
            ["systemctl", "kill", "--kill-who=all", "--signal=SIGKILL", unit],
            timeout=max(0.1, min(10, until - time.monotonic())),
            allow_missing=True,
        )
        if killed.returncode and not cgroup_empty(expected):
            raise life.Denied("failed to terminate the known payload unit")
    while not cgroup_empty(expected) and time.monotonic() < until:
        time.sleep(0.1)
    if not cgroup_empty(expected):
        raise life.Denied("payload cgroup did not empty before cleanup deadline")
    props = unit_properties(unit)
    if props.get("ControlGroup", "") not in ("", expected):
        raise life.Denied("unit changed while stopping")
    if props.get("ActiveState") in ("active", "activating", "reloading"):
        raise life.Denied("payload unit could start more processes")


def parse_vram_csv(text, cards):
    reader = csv.DictReader(io.StringIO(text))
    required = {"device", "VRAM Total Memory (B)", "VRAM Total Used Memory (B)"}
    if not reader.fieldnames or not required <= set(reader.fieldnames):
        raise life.Denied("invalid or unrecognized rocm-smi VRAM CSV schema")
    result = {}
    for row in reader:
        card = row["device"]
        if card not in cards or card in result:
            raise life.Denied("unexpected or duplicate visible GPU in VRAM CSV")
        try:
            total, used = (
                int(row["VRAM Total Memory (B)"]),
                int(row["VRAM Total Used Memory (B)"]),
            )
        except (ValueError, TypeError) as error:
            raise life.Denied("invalid VRAM byte counters") from error
        if total <= 0 or not 0 <= used <= total:
            raise life.Denied("invalid VRAM allocation counts")
        result[card] = {"total": total, "used": used}
    if set(result) != set(cards):
        raise life.Denied("missing GPU in VRAM allocation sample")
    return result


def memory_sample(state, until):
    cards = state["gpu_cards"]
    if len(cards) != 8 or set(cards) != {f"card{i}" for i in range(8)}:
        raise life.Denied(
            "this host profile requires the eight explicitly leased MI300X GPUs"
        )
    text = life.run_checked(
        ["rocm-smi", "--showmeminfo", "vram", "--csv"], until - time.monotonic()
    )
    return parse_vram_csv(text, cards)


def memory_baseline(state, until):
    sample = memory_sample(state, until)
    if any(value["used"] > state["memory_idle_max_bytes"] for value in sample.values()):
        raise life.Denied(
            "GPU memory already occupied; do not terminate an unknown owner"
        )
    return sample


def memory_drain(state, until):
    baseline = state.get("memory_baseline")
    if not baseline:
        raise life.Denied("missing pre-payload VRAM baseline")
    while time.monotonic() < until:
        sample = memory_sample(state, until)
        if all(
            value["total"] == baseline[card]["total"]
            and value["used"]
            <= min(
                state["memory_idle_max_bytes"],
                baseline[card]["used"] + state["memory_drain_tolerance_bytes"],
            )
            for card, value in sample.items()
        ):
            return sample
        time.sleep(min(1.0, max(0.0, until - time.monotonic())))
    raise life.Denied(
        "GPU allocation drain timed out; retain lease, no reset/unknown kill"
    )


def cleanup_docker(state, until):
    label = state["docker_owner_label"]
    if not re.fullmatch("[0-9a-f]{6}", label):
        raise life.Denied("Docker owner label is not the installed runner bare key")

    def run(args):
        return life.run_checked(["docker", *args], until - time.monotonic())

    ids = run(["ps", "-aq", "--no-trunc", "--filter", f"label={label}"]).split()
    for container in ids:
        if not re.fullmatch("[0-9a-f]{64}", container):
            raise life.Denied("unknown container identity")
        inspected = json.loads(run(["inspect", container]))
        labels = inspected[0]["Config"]["Labels"] if len(inspected) == 1 else None
        if not isinstance(labels, dict) or label not in labels:
            raise life.Denied("container ownership changed")
        # The actual runner uses a bare --label KEY for both job and service
        # containers. No /__w mount is required or sufficient for this proof.
        run(["rm", "-f", container])
    if run(["ps", "-aq", "--no-trunc", "--filter", f"label={label}"]):
        raise life.Denied("owned containers remain")
    networks = run(
        ["network", "ls", "-q", "--no-trunc", "--filter", f"label={label}"]
    ).split()
    for network in networks:
        if not re.fullmatch("[0-9a-f]{64}", network):
            raise life.Denied("unknown network identity")
        inspected = json.loads(run(["network", "inspect", network]))
        if (
            len(inspected) != 1
            or label not in (inspected[0].get("Labels") or {})
            or inspected[0].get("Containers")
        ):
            raise life.Denied(
                "network ownership changed or unknown attached containers"
            )
        run(["network", "rm", network])
    if run(["network", "ls", "-q", "--no-trunc", "--filter", f"label={label}"]):
        raise life.Denied("owned networks remain")


class LinuxBoundary:
    def __init__(self, config):
        self.config = config
        self.path = Path(config["active_state"])
        life.trusted(self.path.parent)
        self.nonce = uuid.uuid4().hex
        self.state = {}

    def save(self, state):
        life.write_state(self.path, state)
        self.state = dict(state)

    def load(self):
        return life.read_root_json(self.path)

    def acquire(self, config):
        if self.path.exists():
            old = self.load()
            try:
                life.lease_proof(old)
            except (OSError, KeyError, life.Denied):
                if old.get("unit_spawned") and not old.get("cleanup_complete"):
                    raise life.Denied(
                        "prior unclean cycle requires explicit root recovery"
                    )
            else:
                raise life.Denied("previous cycle still owns the lease")
        owner = os.getpid()
        owner_unit = config.get("owner_unit", "")
        owner_cgroup = "/system.slice/" + owner_unit
        if (
            not owner_unit
            or f"0::{owner_cgroup}\n" not in Path(f"/proc/{owner}/cgroup").read_text()
        ):
            raise life.Denied(
                "outer must run in its protected dedicated systemd control unit"
            )
        lock_info = life.LOCK.lstat()
        if not stat.S_ISREG(lock_info.st_mode) or lock_info.st_uid != 0:
            raise life.Denied("existing shared lease must be a root-owned regular file")
        self.state = {
            "lock_dev": lock_info.st_dev,
            "lock_ino": lock_info.st_ino,
            "owner_pid": owner,
            "owner_start": life.process_identity(owner)[1],
            "owner_unit": owner_unit,
            "owner_cgroup": owner_cgroup,
            "cycle_id": self.nonce,
            "envelope_started": time.monotonic(),
            "barrier": str(
                self.path.with_name(self.path.name + "." + self.nonce + ".start")
            ),
            "holder_unit": f"smg-amd-ci-holder-{self.nonce}.service",
            "child_unit": f"smg-amd-ci-job-{self.nonce}.service",
            "child_cgroup": f"/system.slice/smg-amd-ci-job-{self.nonce}.service",
            "unit_spawned": False,
            "cleanup_complete": False,
            "fixture": config.get("fixture", False),
            "fixture_memory": config.get("fixture_memory", False),
            "terminal_receipt_dir": str(
                (self.path.parent if config.get("fixture") else Path(config["qualification_receipt"]).parent)
                / "terminal-receipts"
            ),
            "gpu_cards": config.get("gpu_cards", [f"card{i}" for i in range(8)]),
            "memory_idle_max_bytes": config.get(
                "memory_idle_max_bytes", 512 * 1024 * 1024
            ),
            "memory_drain_tolerance_bytes": config.get(
                "memory_drain_tolerance_bytes", 64 * 1024 * 1024
            ),
            "docker_owner_label": config.get("docker_owner_label", ""),
            "profile": config["profile"],
            "registration_id": config["registration_id"],
            "config_sha256": config.get("_config_sha256")
            or life.hashlib.sha256(
                Path(config["_config_path"]).read_bytes()
            ).hexdigest(),
            "temp_cleanup_script": config.get("temp_cleanup_script"),
            "temp_cleanup_sha256": config.get("temp_cleanup_sha256"),
            "cleanup_seconds": config["cleanup_seconds"],
            "margin_seconds": config["margin_seconds"],
        }
        self.save(self.state)
        ready = self.path.with_name(self.path.name + "." + self.nonce + ".lease-ready")
        ready.unlink(missing_ok=True)
        # Independent systemd unit: no PartOf/Requires tying it to outer/payload.
        # Do not impose a holder RuntimeMaxSec that unlocks uncertain cleanup.
        command(
            [
                "systemd-run",
                "--unit",
                self.state["holder_unit"],
                "--property=User=root",
                "--property=Slice=system.slice",
                "--property=KillMode=process",
                "--property=Restart=no",
                "/bin/bash",
                str(life.HERE / "amd-ci-hold-host-lease"),
                "--recovery-state",
                str(self.path),
                str(owner),
                str(self.state["owner_start"]),
                str(ready),
                str(config.get("lease_wait_seconds", 21600)),
            ]
        )
        until = time.monotonic() + config.get("lease_wait_seconds", 21600) + 10
        last_unlocked = self.state["envelope_started"]
        held_seen = False
        identity = Path(str(ready) + ".holder-pid")
        while time.monotonic() < until:
            status = ready.read_text().strip() if ready.exists() else None
            if status is not None and status != "acquired":
                # A refusing holder may already have exited. Reject before
                # reading its /proc identity; there is no payload to recover.
                raise life.Denied(f"lease was not acquired: {status}")
            if identity.exists():
                life.trusted(identity)
                pid = int(identity.read_text().strip())
                cgroup = "/system.slice/" + self.state["holder_unit"]
                if f"0::{cgroup}\n" not in Path(f"/proc/{pid}/cgroup").read_text():
                    raise life.Denied("announced holder is not in its independent unit")
                self.state.update(
                    holder_pid=pid,
                    holder_start=life.process_identity(pid)[1],
                    holder_cgroup=cgroup,
                )
                stamp = time.monotonic()
                try:
                    held = life.holder_fd_status(self.state)
                except (OSError, life.Denied):
                    held = None  # Unknown is never evidence of unlocked time.
                last_unlocked, held_seen = observe_lease_clock(
                    last_unlocked, held_seen, stamp, held
                )
            if status == "acquired":
                life.lease_proof(self.state)
                props = unit_properties(self.state["holder_unit"])
                if (
                    int(props.get("MainPID", "0")) != self.state["holder_pid"]
                    or props.get("ControlGroup") != self.state["holder_cgroup"]
                ):
                    raise life.Denied("independent holder identity changed")
                self.state["envelope_started"] = last_unlocked
                self.save(self.state)
                return self.state
            time.sleep(0.5)
        raise life.Denied("bounded lease acquisition expired")

    def spawn_once(self, state):
        life.lease_proof(self.load())
        # Persist the planned unique unit BEFORE creating any payload. Recovery
        # can prove its absence/emptiness even if owner dies during systemd-run.
        if not state.get("fixture"):
            life.check_no_existing_listener(self.config)
        if not state.get("fixture") or state.get("fixture_memory"):
            state["memory_baseline"] = memory_baseline(state, state["prep_deadline"])
            self.save(state)
        state["unit_spawned"] = True
        state["unit_observed"] = False
        self.save(state)
        if not state.get("fixture"):
            life.write_state(
                life.ACTIVE_REF,
                {
                    "config": self.config["_config_path"],
                    "state": str(self.path),
                    "cycle": state["cycle_id"],
                },
            )
        remaining = max(1, int(state["execution_deadline"] - time.monotonic()))
        args = [
            "systemd-run",
            "--unit",
            state["child_unit"],
            "--property=User=ghrunner",
            "--property=Slice=system.slice",
            "--property=KillMode=control-group",
            "--property=TimeoutStopSec=5",
            f"--property=RuntimeMaxSec={remaining}",
            "--property=Restart=no",
            sys.executable,
            "-I",
            str(life.HERE / "lifecycle.py"),
            "listener-child",
            "--config",
            self.config["_config_path"],
            "--state",
            str(self.path),
            "--cycle",
            state["cycle_id"],
        ]
        if state.get("fixture"):
            args[1:1] = ["--property=Type=notify", "--property=NotifyAccess=all"]
        self.payload = subprocess.Popen(
            args[:1] + ["--wait", "--quiet"] + args[1:],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        until = min(state["prep_deadline"], time.monotonic() + 10)
        while time.monotonic() < until:
            props = unit_properties(state["child_unit"])
            pid = int(props.get("MainPID", "0"))
            if pid > 1:
                if props.get("ControlGroup") != state["child_cgroup"]:
                    raise life.Denied("payload cgroup differs from recorded scope")
                if state["child_cgroup"] == state["holder_cgroup"]:
                    raise life.Denied("payload and holder must not share a cgroup")
                state.update(
                    listener_pid=pid,
                    listener_start=life.process_identity(pid)[1],
                    unit_observed=True,
                )
                self.save(state)
                # Re-evaluate at the actual barrier release, not just before
                # systemd-run. The child cannot claim before this root write.
                if not life.calendar_ready(self.config).ready:
                    raise life.Denied(
                        "calendar changed before Listener barrier release"
                    )
                barrier = Path(state["barrier"])
                fd = os.open(
                    barrier, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o644
                )
                os.close(fd)
                return
            time.sleep(0.1)
        raise life.Denied("finite child never reached the start barrier")

    def poll(self):
        # Wait on our exact systemd-run --wait subprocess. No repeated Docker,
        # systemctl, node GPU queries or background monitoring daemon.
        code = self.payload.poll()
        if code is None:
            return None
        life.lease_proof(self.load())
        props = unit_properties(self.state["child_unit"])
        if not cgroup_empty(self.state["child_cgroup"]):
            return None
        return int(props.get("ExecMainStatus", str(code)))

    def stop_owned(self):
        state = self.load()
        life.lease_proof(state)
        stop_owned_unit(state, state["release_deadline"] - state["margin_seconds"])

    def cleanup(self):
        life.recover(self.path)

    def finish_owner(self):
        # The holder follows actual owner death; do not kill/unlock it here.
        # Read-back is required even if an earlier recovery helper succeeded.
        state = self.load()
        life.lease_proof(state)
        if not state.get("cleanup_complete"):
            raise life.Denied("cleanup is not complete")
        if hasattr(self, "payload"):
            try:
                self.payload.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                self.payload.terminate()
                try:
                    self.payload.communicate(timeout=1)
                except subprocess.TimeoutExpired:
                    self.payload.kill()
                    self.payload.communicate(timeout=1)


def fixture_owner(config_path):
    config = life.read_root_json(config_path)
    if config.get("fixture") is not True or config.get("job_seconds") != 20:
        raise life.Denied("only the fixed qualification fixture is supported")
    config["_config_path"] = str(config_path)
    result = life.finite_cycle(config, LinuxBoundary(config))
    print(json.dumps(result), flush=True)


def _qualification_probe(state_path, receipt_path, *, memory=False, ownership):
    """ROOT ONLY: finite sleep-unit/SIGKILL fixture, never Listener/Docker/GPU.

    This routine acquires the existing shared lease itself. Do not invoke while
    a parent holds that lease. Missing GitHub cohort metadata is irrelevant to
    this fixed no-Listener payload; normal admission still requires it.
    """
    for name in life.source_hashes():
        life.trusted(life.HERE / name)
    if (
        not state_path
        or not receipt_path
        or not re.fullmatch(
            r"/run/smg-amd-ci/probe-[0-9a-f]{32}/state.json", str(state_path)
        )
    ):
        raise life.Denied(
            "probe requires a fresh /run/smg-amd-ci/probe-<32hex>/state.json"
        )
    life.trusted(state_path.parent.parent)
    life.trusted(receipt_path.parent)
    state_path.parent.mkdir(mode=0o755, exist_ok=False)
    ownership["created"] = True  # only this successful atomic mkdir grants cleanup
    state_path.parent.chmod(0o755)
    life.trusted(state_path.parent)
    config_path = state_path.parent / "probe.json"
    config = {
        "fixture": True,
        "fixture_memory": memory,
        "kind": "pr",
        "profile": "fixed-no-listener-probe",
        "registration_id": 0,
        "active_state": str(state_path),
        "job_seconds": 20,
        "prep_seconds": 10,
        "cleanup_seconds": 20,
        "margin_seconds": 5,
        "lease_wait_seconds": 30,
        "_config_path": str(config_path),
        "docker_owner_label": "",
    }
    owner_unit = "smg-amd-ci-probe-owner-" + uuid.uuid4().hex + ".service"
    config["owner_unit"] = owner_unit
    if not life.calendar_ready(config).ready:
        raise life.Denied(
            "fixed probe cannot fit before Router reservation; no unit started"
        )
    life.write_state(config_path, config)
    command(
        [
            "systemd-run",
            "--unit",
            owner_unit,
            "--property=User=root",
            "--property=KillMode=process",
            "--property=Restart=no",
            "--property=RuntimeMaxSec=90",
            "--property=TimeoutStopSec=5",
            sys.executable,
            "-I",
            str(life.HERE / "lifecycle.py"),
            "fixture-owner",
            "--config",
            str(config_path),
        ]
    )
    until = time.monotonic() + 45
    state = None
    while time.monotonic() < until:
        if state_path.exists():
            value = life.read_root_json(state_path)
            if value.get("holder_pid") and value.get("unit_observed"):
                life.lease_proof(value)
                props = unit_properties(value["child_unit"])
                if (
                    props.get("ActiveState") == "active"
                    and props.get("SubState") == "running"
                ):
                    state = value
                    break  # Type=notify is ready only after fixture ignores TERM
        time.sleep(0.1)
    if state is None:
        # Owner's finite preparation and independently bounded unit recover it.
        # No generic host cleanup, foreign unit kill or fake qualification.
        raise life.Denied("fixed fixture did not reach readiness; no receipt written")
    life.lease_proof(state)
    owner_props = unit_properties(owner_unit)
    if int(owner_props.get("MainPID", "0")) != state["owner_pid"]:
        raise life.Denied("probe owner identity differs from root state")
    command(["systemctl", "kill", "--kill-who=main", "--signal=SIGKILL", owner_unit])
    limit = time.monotonic() + 2
    while life.owner_alive(state) and time.monotonic() < limit:
        time.sleep(0.01)
    if life.owner_alive(state):
        raise life.Denied("fixture owner survived SIGKILL")
    life.lease_proof(state)  # actual original FD9 remains held after service death
    if cgroup_empty(state["child_cgroup"]):
        raise life.Denied("fixture did not observe a live payload during recovery hold")
    held_after_owner_exit = True
    limit = time.monotonic() + config["cleanup_seconds"] + 8
    while time.monotonic() < limit:
        current = life.read_root_json(state_path)
        alive = Path(f"/proc/{state['holder_pid']}").exists()
        if current.get("cleanup_complete") and not alive:
            break
        time.sleep(0.1)
    else:
        raise life.Denied(
            "holder did not recover/exit; same lease remains quarantined if uncertain"
        )
    if not cgroup_empty(state["child_cgroup"]):
        raise life.Denied("payload cgroup still populated after recovery")
    receipt = {
        "source_hashes": life.source_hashes(),
        "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
        "facts": {
            "owner_signal": "SIGKILL",
            "held_after_owner_exit": held_after_owner_exit,
            "cleanup_complete": True,
            "holder_exited": True,
            "holder_cgroup": state["holder_cgroup"],
            "payload_cgroup": state["child_cgroup"],
            "memory_baseline": current.get("memory_baseline"),
            "memory_final": current.get("memory_final"),
            "owner_unit": owner_unit,
            "holder_unit": state["holder_unit"],
            "child_unit": state["child_unit"],
        },
        "scope": (
            "Actual fixed sleep payload and owner death; no Listener, Docker workload, GPU workload or GitHub CI. VRAM is read-only under lease when --memory is explicitly selected."
        ),
    }
    # Failed owner and any failed payload metadata are ours, uniquely named and
    # now empty. No persistent fixture process or failed-unit object is needed.
    for unit in (owner_unit, state["child_unit"], state["holder_unit"]):
        props = unit_properties(unit)
        if props.get("LoadState") == "loaded":
            if props.get("ActiveState") not in ("inactive", "failed") or int(
                props.get("MainPID", "0")
            ):
                raise life.Denied(
                    "fixture unit has not stopped; do not reset its metadata"
                )
            command(["systemctl", "reset-failed", unit], allow_missing=True)
    return receipt


def cleanup_fixed_probe(state_path):
    """Bounded cleanup of this invocation's fixed CPU fixture and unit metadata.

    Unknown cleanup keeps the real holder locked. Never kill that holder after
    a submitted payload unless its own verified recovery already completed.
    """
    config_path = state_path.parent / "probe.json"
    if not config_path.exists():
        return
    config = life.read_root_json(config_path)
    owner = config.get("owner_unit", "")
    if not config.get("fixture") or not re.fullmatch(
        r"smg-amd-ci-probe-owner-[0-9a-f]{32}\.service", owner
    ):
        raise life.Denied("unknown probe ownership; no cleanup attempted")
    props = unit_properties(owner)
    if props.get("ActiveState") in ("active", "activating"):
        command(
            ["systemctl", "kill", "--kill-who=all", "--signal=SIGTERM", owner],
            allow_missing=True,
        )
    until = time.monotonic() + 35
    while time.monotonic() < until:
        value = life.read_root_json(state_path) if state_path.exists() else {}
        units = [owner]
        if value:
            if value.get("owner_unit") != owner or not value.get("fixture"):
                raise life.Denied("probe state ownership changed")
            units += [value["holder_unit"], value["child_unit"]]
            if not life.owner_alive(value) and not value.get("unit_spawned"):
                # No payload was ever submitted; safely end our own lease waiter.
                # Includes its flock helper, never a different host lease owner.
                command(
                    [
                        "systemctl",
                        "kill",
                        "--kill-who=all",
                        "--signal=SIGTERM",
                        value["holder_unit"],
                    ],
                    allow_missing=True,
                )
        settled = True
        for unit in units:
            props = unit_properties(unit)
            control = Path("/sys/fs/cgroup/system.slice") / unit
            if control.exists() and any(
                path.read_text().strip() for path in control.rglob("cgroup.procs")
            ):
                settled = False
                continue
            if props.get("ActiveState") in (
                "active",
                "activating",
                "deactivating",
            ) or int(props.get("MainPID", "0")):
                settled = False
            elif props.get("LoadState") == "loaded":
                command(["systemctl", "reset-failed", unit], allow_missing=True)
                after = unit_properties(unit)
                if after.get("ActiveState") == "failed":
                    settled = False
        if settled:
            return
        time.sleep(0.2)
    raise life.Denied(
        "fixed fixture cleanup is incomplete; unknown recovery retains its lease and no qualification is granted"
    )


def qualification_probe(state_path, receipt_path, *, memory=False):
    # An existence snapshot is not ownership: another invocation can win mkdir
    # afterward. Only this call's successful atomic creation grants cleanup.
    ownership = {"created": False}
    try:
        receipt = _qualification_probe(
            state_path, receipt_path, memory=memory, ownership=ownership
        )
    finally:
        if ownership["created"]:
            cleanup_fixed_probe(state_path)
    # No receipt is granted until even our own failed-unit metadata settled.
    life.write_state(receipt_path, receipt)
    print(json.dumps(receipt), flush=True)
