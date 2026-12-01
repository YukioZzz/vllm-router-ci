#!/usr/bin/env python3
"""Finite shared-runner admission proposal. Disabled until protected inputs exist.

No GitHub queue manipulation. Only the copied holder opens the existing lease.
Linux/systemd/Docker integration below requires real installation qualification;
CPU fixtures are not installation or hardware evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from calendar_policy import Overheads, WorkloadProfile, next_admission

LOCK = Path("/run/lock/amd-ci-gpu.lock")
ACTIVE_REF = Path("/run/smg-amd-ci/active-registration.json")
HERE = Path(__file__).resolve().parent
sys.modules.setdefault("lifecycle", sys.modules[__name__])


class Denied(RuntimeError):
    pass


def trusted(path: Path) -> None:
    if not path.is_absolute():
        raise Denied("trusted path must be absolute")
    for item in (path, *path.parents):
        st = item.lstat()
        if item.is_symlink() or st.st_uid != 0 or st.st_mode & 0o022:
            raise Denied(f"not root-controlled: {item}")


def read_root_json(path: Path) -> dict:
    trusted(path)
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise Denied("expected a JSON object")
    return data


def write_state(path: Path, data: dict) -> None:
    trusted(path.parent)
    temp = path.with_suffix(".new")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    try:
        os.fchmod(fd, 0o644)  # public non-secret cycle metadata; readable by ghrunner
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def process_identity(pid: int) -> tuple[int, int]:
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1].split()
    return int(fields[1]), int(fields[19])


LEGACY_LABELS = frozenset({"1-gpu-mi300x", "4-gpu-mi300x", "8-gpu-mi300x"})
SPLIT = {
    331464: (frozenset({"1-gpu-mi300x", "4-gpu-mi300x"}), "benchmark", 21600),
    331467: (frozenset({"8-gpu-mi300x"}), "pd", 10200),
}


def temporary_expiry(config, now):
    if config.get("routing_mode") != "temporary-mixed":
        return None
    from datetime import time as walltime
    from datetime import timedelta

    issued = datetime.fromisoformat(
        config["temporary_issued_at_utc"].replace("Z", "+00:00")
    )
    expiry = datetime.fromisoformat(
        config["temporary_expires_at_utc"].replace("Z", "+00:00")
    )
    if issued.tzinfo is None or expiry.tzinfo is None:
        raise Denied("temporary routing requires aware UTC timestamps")
    issued, expiry, now = (
        issued.astimezone(timezone.utc),
        expiry.astimezone(timezone.utc),
        now.astimezone(timezone.utc),
    )
    sunday = datetime.combine(
        issued.date() + timedelta(days=(6 - issued.weekday()) % 7),
        walltime(0),
        timezone.utc,
    )
    if not issued <= now < expiry or not issued < expiry <= min(
        issued + timedelta(hours=24), sunday
    ):
        raise Denied(
            "temporary mixed routing expired, future-issued or exceeds24h/Sunday00; leave jobs queued"
        )
    return expiry


def validate_routing(config, cohort):
    node = config["registration_id"]
    if node not in SPLIT or not cohort.get("eligible_workflows"):
        raise Denied("unreviewed existing registration/workflow set")
    mode = config.get("routing_mode")
    if mode != cohort.get("routing_mode"):
        raise Denied("protected routing mode mismatch")
    if tuple(
        config[k] for k in ("prep_seconds", "cleanup_seconds", "margin_seconds")
    ) != (900, 600, 300):
        raise Denied("reviewed full overheads must remain15+10+5minutes")
    if mode == "temporary-mixed":
        if config["kind"] != "benchmark" or config["job_seconds"] != 21600:
            raise Denied(
                "mixed registration needs360minute job/390minute full envelope"
            )
        if (
            set(config.get("protected_selector_labels", [])) != LEGACY_LABELS
            or set(cohort.get("known_matching_labels", [])) != LEGACY_LABELS
        ):
            raise Denied("temporary mode must retain allthree known legacy selectors")
        if cohort.get("label_evidence_kind") != "matching-job-selectors-not-exhaustive":
            raise Denied("do not misstate job selectors as full label inventory")
        for key in ("temporary_issued_at_utc", "temporary_expires_at_utc"):
            if config.get(key) != cohort.get(key):
                raise Denied("temporary expiry differs from protected record")
        temporary_expiry(config, datetime.now(timezone.utc))
    elif mode == "conservative-mixed":
        if (
            type(node) is not int
            or cohort.get("registration_id") != node
            or config["kind"] != "benchmark"
            or config["job_seconds"] != 21600
            or cohort.get("kind") != "benchmark"
            or cohort.get("job_seconds") != 21600
        ):
            raise Denied(
                "unpartitioned registrations require360minute job/390minute full envelope"
            )
        for record in (config, cohort):
            if any(key.startswith("temporary_") for key in record):
                raise Denied(
                    "permanent conservative mode cannot carry temporary timestamps"
                )
            if "server_routing_input" in record:
                raise Denied(
                    "conservative mode must not claim server label partitioning"
                )
    elif mode == "permanent-split":
        labels, kind, seconds = SPLIT[node]
        if (
            set(config.get("configured_custom_labels", [])) != labels
            or config["kind"] != kind
            or config["job_seconds"] != seconds
        ):
            raise Denied("existing two-registration split/budget mismatch")
        routing = cohort.get("server_routing_input", {})
        if (
            routing.get("registration_id") != node
            or routing.get("source_kind")
            not in ("runner-labels-api", "maintainer-settings-readback")
            or routing.get("status") != "confirmed-after-change"
        ):
            raise Denied("specific server label change/readback is still pending")
        if set(routing.get("custom_labels", [])) != labels or set(
            routing.get("default_labels", [])
        ) != {"self-hosted", "Linux", "X64"}:
            raise Denied("complete server label readback differs from reviewed split")
        if node == 331467 and cohort.get("bfcl_state") != "disabled_manually":
            raise Denied("PD170 cannot accept enabledBFCL360; reroute/rebudget first")
    else:
        raise Denied("unclassified routing mode")


def calendar_ready(config: dict, now=None):
    expiry = temporary_expiry(config, now or datetime.now(timezone.utc))
    kind = config["kind"]
    mode = config.get("routing_mode")
    if mode not in (None, "temporary-mixed", "permanent-split", "conservative-mixed"):
        raise Denied("unclassified calendar routing mode")
    if mode == "conservative-mixed":
        if (
            type(config.get("registration_id")) is not int
            or config["registration_id"] not in SPLIT
            or kind != "benchmark"
            or config["job_seconds"] != 21600
            or tuple(
                config[k] for k in ("prep_seconds", "cleanup_seconds", "margin_seconds")
            )
            != (900, 600, 300)
            or any(key.startswith("temporary_") for key in config)
        ):
            raise Denied("invalid conservative full390 calendar profile")
        # The Listener cannot know whether its next job is PD or benchmark.
        # Reserve every mixed admission as PD, retaining the full360job budget.
        kind = "pd"
    decision = next_admission(
        now or datetime.now(timezone.utc),
        WorkloadProfile(kind, config["job_seconds"]),
        Overheads(
            config["prep_seconds"], config["cleanup_seconds"], config["margin_seconds"]
        ),
    )
    if expiry is not None and decision.expected_end_utc > expiry:
        raise Denied(
            "complete mixed envelope cannot finish before fixed expiry; leave queued"
        )
    return decision


def validate_config(config: dict, cohort: dict, registration: dict) -> None:
    if config.get("enabled") is not True:
        raise Denied("configuration disabled")
    required = (
        "registration_id",
        "profile",
        "runner_root",
        "work_root",
        "kind",
        "job_seconds",
        "prep_seconds",
        "cleanup_seconds",
        "margin_seconds",
        "docker_owner_label",
        "listener_sha256",
        "worker_sha256",
    )
    if any(key not in config for key in required):
        raise Denied("incomplete protected profile")
    if config["registration_id"] != registration.get("agentId"):
        raise Denied("local registration identity mismatch")
    if registration.get("workFolder") != config["work_root"]:
        raise Denied("protected work root does not match actual .runner workFolder")
    if not Path(config["work_root"]).is_absolute() or config["work_root"] in (
        "/",
        "/data",
        "/models",
    ):
        raise Denied("work root must be a concrete protected registration directory")
    for key in (
        "registration_id",
        "profile",
        "kind",
        "job_seconds",
        "docker_owner_label",
        "work_root",
    ):
        if config[key] != cohort.get(key):
            raise Denied(f"unattested registration cohort: {key}")
    validate_routing(config, cohort)
    if not isinstance(config["docker_owner_label"], str) or not re.fullmatch(
        r"[0-9a-f]{6}", config["docker_owner_label"]
    ):
        raise Denied("missing concrete exclusive Docker ownership label")
    calendar_ready(config)  # validates finite positive complete bounds
    if config["margin_seconds"] < 10:
        raise Denied("margin must cover holder cadence and bounded supervisor exit")
    root = Path(config["runner_root"])
    for binary, field in [
        ("Runner.Listener", "listener_sha256"),
        ("Runner.Worker", "worker_sha256"),
    ]:
        actual = hashlib.sha256((root / "bin" / binary).read_bytes()).hexdigest()
        if actual != config[field]:
            raise Denied(f"installed {binary} differs from protected source identity")


def holder_fd_status(state: dict, lock_path: Path = LOCK) -> bool:
    pid = state["holder_pid"]
    if process_identity(pid)[1] != state["holder_start"]:
        raise Denied("holder PID was reused")
    actual = lock_path.stat()
    held = Path(f"/proc/{pid}/fd/9").stat()
    expected = (state["lock_dev"], state["lock_ino"])
    if (actual.st_dev, actual.st_ino) != expected or (
        held.st_dev,
        held.st_ino,
    ) != expected:
        raise Denied("not the acquired shared lock inode")
    info = Path(f"/proc/{pid}/fdinfo/9").read_text()
    if re.search(r"FLOCK\s+ADVISORY\s+WRITE", info):
        return True
    if "lock:" in info:
        raise Denied("unrecognized lock state on holder FD")
    return False


def lease_proof(state: dict, lock_path: Path = LOCK) -> None:
    # FLOCK's kernel PID can be the short-lived flock(1) helper. Its actual
    # owning FD9 description, not a guessed /proc/locks PID, proves custody.
    if not holder_fd_status(state, lock_path):
        raise Denied("holder FD has no exclusive flock")


def run_checked(args, seconds: float):
    if seconds <= 0:
        raise Denied("cleanup deadline exhausted")
    return subprocess.run(
        args, check=True, capture_output=True, text=True, timeout=min(seconds, 30)
    ).stdout.strip()


def docker_label(runner_bytes: bytes) -> str:
    # File.ReadAllText(UTF8) strips the BOM; IOUtil lowercases the ENTIRE
    # string before SHA256. Preserve whitespace. ASCII makes Python lower()
    # exactly equivalent to .NET invariant lowercase for accepted inputs.
    text = runner_bytes.decode("utf-8-sig")
    if not text.isascii():
        raise Denied(
            "non-ASCII .runner requires invariant-lowercase compatibility review"
        )
    return hashlib.sha256(text.lower().encode("utf-8")).hexdigest()[:6]


def adopt_holder(state, path):
    """Recover the acquired lease if supervisor died before recording its PID.

    Only the direct holder parent with FD9 on the actual shared inode can adopt;
    root state and its pre-recorded independent unit cgroup also have to match.
    """
    pid = os.getppid()
    expected = "/system.slice/" + state["holder_unit"]
    if f"0::{expected}\n" not in Path(f"/proc/{pid}/cgroup").read_text():
        raise Denied("recovery helper is not the registered holder child")
    proof = {
        "holder_pid": pid,
        "holder_start": process_identity(pid)[1],
        "lock_dev": state["lock_dev"],
        "lock_ino": state["lock_ino"],
    }
    lease_proof(proof)
    state.update(proof, holder_cgroup=expected)
    write_state(path, state)


def retain_terminal_receipt(state: dict) -> None:
    """Publish one exact, immutable terminal record while the original lease is held.

    A fixture never writes a production receipt. No history is reconstructed.
    Failure propagates through recover(), so its holder cannot release the lease.
    """
    if state.get("fixture") is True:
        return
    if state.get("cleanup_complete") is not True:
        raise Denied("cannot retain incomplete terminal cleanup")
    cycle = state.get("cycle_id")
    if not isinstance(cycle, str) or not re.fullmatch(r"[0-9a-f]{32}", cycle):
        raise Denied("invalid terminal cycle identity")
    if (
        type(state.get("unit_spawned")) is not bool
        or not isinstance(state.get("profile"), str)
        or not state["profile"]
        or not isinstance(state.get("config_sha256"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", state["config_sha256"])
        or any(type(state.get(key)) is not int or state[key] <= 0 for key in (
            "registration_id", "owner_pid", "owner_start", "holder_pid", "holder_start",
            "lock_dev", "lock_ino",
        ))
    ):
        raise Denied("terminal receipt lacks original cycle identity")
    directory = Path(state["terminal_receipt_dir"])
    if directory.name != "terminal-receipts":
        raise Denied("invalid terminal receipt directory")
    trusted(directory.parent)
    directory.mkdir(mode=0o700, exist_ok=True)
    trusted(directory)
    if directory.stat().st_mode & 0o077:
        raise Denied("terminal receipt directory must be private")
    if state.get("unit_spawned"):
        cards = {f"card{i}" for i in range(8)}
        for field in ("memory_baseline", "memory_final"):
            sample = state.get(field)
            if not isinstance(sample, dict) or set(sample) != cards:
                raise Denied("terminal receipt lacks exact eight-GPU memory sample")
            for value in sample.values():
                if (
                    not isinstance(value, dict)
                    or type(value.get("total")) is not int
                    or type(value.get("used")) is not int
                    or not 0 <= value["used"] <= value["total"]
                    or value["total"] <= 0
                ):
                    raise Denied("invalid terminal memory counters")
    fields = (
        "cycle_id", "profile", "registration_id", "config_sha256",
        "owner_pid", "owner_start", "holder_pid", "holder_start",
        "holder_unit", "holder_cgroup", "child_unit", "child_cgroup",
        "listener_pid", "listener_start", "worker_pid", "worker_start",
        "lock_dev", "lock_ino", "unit_spawned", "cleanup_complete",
        "cleanup_finished_monotonic", "gpu_cards", "memory_baseline",
        "memory_final", "memory_idle_max_bytes", "memory_drain_tolerance_bytes",
    )
    receipt = {key: state[key] for key in fields if key in state}
    receipt.update(
        schema_version=1,
        source_hashes=source_hashes(),
        boot_id=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    )
    payload = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    if len(payload) > 131072:
        raise Denied("terminal receipt exceeds bounded metadata size")
    target = directory / (cycle + ".json")
    temp = directory / ("." + cycle + "." + str(os.getpid()) + "." + os.urandom(8).hex())
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fchmod(stream.fileno(), 0o444)
            os.fsync(stream.fileno())
        try:
            os.link(temp, target, follow_symlinks=False)  # Atomic, never overwrite.
        except FileExistsError:
            existing = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                meta = os.fstat(existing)
                if (
                    not stat.S_ISREG(meta.st_mode)
                    or meta.st_uid != 0
                    or stat.S_IMODE(meta.st_mode) != 0o444
                    or os.read(existing, 131073) != payload
                ):
                    raise Denied("existing terminal receipt differs")
            finally:
                os.close(existing)
    finally:
        temp.unlink(missing_ok=True)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)


def recover(path: Path) -> None:
    """Only the still-held original lease permits scoped recovery queries."""
    from linux_boundary import (
        cleanup_docker,
        drain_owner_helpers,
        memory_drain,
        stop_owned_unit,
    )

    state = read_root_json(path)
    if not state.get("holder_pid"):
        adopt_holder(state, path)
    lease_proof(state)
    if state.get("cleanup_complete"):
        retain_terminal_receipt(state)
        return
    until = min(
        state.get("release_deadline", float("inf")) - state["margin_seconds"],
        time.monotonic() + state["cleanup_seconds"],
    )
    drain_owner_helpers(state, until)
    if not state.get("unit_spawned"):
        # No submitted payload or action preparation; only owner helper commands
        # need draining. Never clean containers left by a different old cycle.
        state["cleanup_complete"] = True
        write_state(path, state)
        retain_terminal_receipt(state)
        return
    stop_owned_unit(state, until)
    if not state.get("fixture"):
        cleanup_docker(state, until)
        temp_script = Path(state["temp_cleanup_script"])
        trusted(temp_script)
        if (
            hashlib.sha256(temp_script.read_bytes()).hexdigest()
            != state["temp_cleanup_sha256"]
        ):
            raise Denied("owned temp cleanup script changed after admission")
        run_checked(["/bin/bash", str(temp_script)], until - time.monotonic())
    if not state.get("fixture") or state.get("fixture_memory"):
        state["memory_final"] = memory_drain(state, until)
    state["cleanup_complete"] = True
    state["cleanup_finished_monotonic"] = time.monotonic()
    write_state(path, state)
    retain_terminal_receipt(state)


def verify_started(config_path: Path | None = None):
    active = read_root_json(ACTIVE_REF)
    if config_path is None:
        config_path = Path(active["config"])
    if str(config_path) != active.get("config"):
        raise Denied("hook selected a different protected registration config")
    config = read_root_json(config_path)
    if config["active_state"] != active.get("state"):
        raise Denied("active protected config/state mismatch")
    state_path = Path(config["active_state"])
    state = read_root_json(state_path)
    if hashlib.sha256(config_path.read_bytes()).hexdigest() != state.get(
        "config_sha256"
    ):
        raise Denied("protected config changed after admission")
    lease_proof(state)
    if state.get("cycle_id") != active.get("cycle") or state.get("cleanup_complete"):
        raise Denied("hook uses an inactive cycle")
    if (
        state.get("profile") != config["profile"]
        or state.get("registration_id") != config["registration_id"]
    ):
        raise Denied("active cycle profile mismatch")
    _, start = process_identity(state["owner_pid"])
    if start != state["owner_start"]:
        raise Denied("outer owner identity mismatch")
    listener_pid = state["listener_pid"]
    if process_identity(listener_pid)[1] != state["listener_start"]:
        raise Denied("Listener PID was reused")
    listener_executable = Path(f"/proc/{listener_pid}/exe").resolve()
    if (
        hashlib.sha256(listener_executable.read_bytes()).hexdigest()
        != config["listener_sha256"]
    ):
        raise Denied("Listener binary mismatch")
    worker = None
    pid = os.getppid()
    while pid > 1:
        executable = Path(f"/proc/{pid}/exe").resolve()
        if executable.name == "Runner.Worker":
            if (
                hashlib.sha256(executable.read_bytes()).hexdigest()
                != config["worker_sha256"]
            ):
                raise Denied("Worker binary mismatch")
            worker = (pid, process_identity(pid)[1])
        if pid == state.get("listener_pid"):
            break
        pid = process_identity(pid)[0]
    else:
        raise Denied("hook is not a descendant of admitted Listener")
    if worker is None:
        raise Denied("no actual Worker ancestor")
    cgroup = Path(f"/proc/{worker[0]}/cgroup").read_text()
    if f"0::{state['child_cgroup']}\n" not in cgroup:
        raise Denied("Worker not in admitted child cgroup")
    if time.monotonic() > state["prep_deadline"] and not state.get("worker_pid"):
        raise Denied("idle/preparation allowance exceeded")
    if (
        state.get("worker_pid")
        and (state["worker_pid"], state["worker_start"]) != worker
    ):
        raise Denied("--once cycle attempted a second Worker")
    state["worker_pid"], state["worker_start"] = worker
    # No hook invocation can extend the original execution deadline.
    state.setdefault(
        "job_deadline",
        min(state["execution_deadline"], time.monotonic() + config["job_seconds"]),
    )
    write_state(state_path, state)
    return config["work_root"]


def check_hook_env(config):
    raw = (Path(config["runner_root"]) / ".env").read_bytes()
    if hashlib.sha256(raw).hexdigest() != config.get("runner_env_sha256"):
        raise Denied("runner .env differs from protected hook configuration")
    effective = {}
    for line in raw.decode("utf-8-sig").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            if key:
                effective[key] = value
    for kind in ("started", "completed"):
        key = "ACTIONS_RUNNER_HOOK_JOB_" + kind.upper()
        if effective.get(key) != config[f"{kind}_hook"]:
            raise Denied("runner .env would override the admitted hook path")
    # Never print environment content; .env may contain unrelated private data.


def load_profile(path: Path):
    config = read_root_json(path)
    if config.get("enabled") is not True:
        raise Denied("configuration disabled")
    if config.get("fixture"):
        raise Denied("normal admission cannot use fixture mode")
    cohort = read_root_json(Path(config["cohort_evidence"]))
    raw = (Path(config["runner_root"]) / ".runner").read_bytes()
    expected = hashlib.sha256(raw).hexdigest()
    if expected != config.get("runner_config_sha256") or expected != cohort.get(
        "runner_config_sha256"
    ):
        raise Denied(".runner bytes differ from protected cohort binding")
    if docker_label(raw) != config.get("docker_owner_label"):
        raise Denied("Docker label differs from actual installed registration")
    validate_config(config, cohort, json.loads(raw.decode("utf-8-sig")))
    roots = config.get("exclusive_runner_roots")
    if not isinstance(roots, list) or config["runner_root"] not in roots:
        raise Denied("registration root inventory is missing")
    labels = [docker_label((Path(root) / ".runner").read_bytes()) for root in roots]
    if len(set(labels)) != len(labels):
        raise Denied("Docker ownership label collides with another local registration")
    for kind in ("started", "completed"):
        hook = Path(config[f"{kind}_hook"])
        trusted(hook)
        body = hook.read_bytes()
        if hashlib.sha256(body).hexdigest() != config[f"{kind}_hook_sha256"]:
            raise Denied(f"{kind} hook differs from protected integration")
        if kind == "started" and (
            b"SMG_AMD_PRECLAIM_START_V1" not in body
            or b"find_runner_worker" in body
            or b"ACQUIRE_TIMEOUT_SECONDS" in body
        ):
            raise Denied("STARTED still has legacy late-acquisition behavior")
    temp_script = Path(config["temp_cleanup_script"])
    trusted(temp_script)
    if (
        hashlib.sha256(temp_script.read_bytes()).hexdigest()
        != config["temp_cleanup_sha256"]
    ):
        raise Denied("temp cleanup script differs from protected integration")
    check_hook_env(config)
    config["_config_path"] = str(path)
    config["_config_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return config


def source_hashes():
    return {
        name: hashlib.sha256((HERE / name).read_bytes()).hexdigest()
        for name in (
            "lifecycle.py",
            "linux_boundary.py",
            "amd-ci-hold-host-lease",
            "calendar_policy.py",
        )
    }


def require_runtime_seams(config):
    """Require an actual root-generated fixed-payload probe of this exact source."""
    if not config.get("qualification_receipt"):
        raise Denied(
            "REQUIRED INTEGRATION: missing exact-source Linux qualification receipt"
        )
    receipt = read_root_json(Path(config["qualification_receipt"]))
    if receipt.get("source_hashes") != source_hashes():
        raise Denied("REQUIRED INTEGRATION: qualification receipt source mismatch")
    if (
        receipt.get("boot_id")
        != Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    ):
        raise Denied("REQUIRED INTEGRATION: qualification receipt is from another boot")
    facts = receipt.get("facts", {})
    if (
        facts.get("owner_signal") != "SIGKILL"
        or not facts.get("held_after_owner_exit")
        or not facts.get("cleanup_complete")
        or not facts.get("holder_exited")
        or not facts.get("holder_cgroup")
        or facts.get("holder_cgroup") == facts.get("payload_cgroup")
    ):
        raise Denied(
            "REQUIRED INTEGRATION: incomplete independent-holder lifecycle probe"
        )
    memory_path = config.get("memory_qualification_receipt")
    if not memory_path:
        raise Denied(
            "REQUIRED MEMORY CHECK: missing read-only VRAM qualification receipt"
        )
    memory = read_root_json(Path(memory_path))
    if (
        memory.get("source_hashes") != source_hashes()
        or memory.get("boot_id") != receipt["boot_id"]
    ):
        raise Denied("REQUIRED MEMORY CHECK: source or boot mismatch")
    before, after = (
        memory.get("facts", {}).get("memory_baseline"),
        memory.get("facts", {}).get("memory_final"),
    )
    cards = {f"card{i}" for i in range(8)}
    if (
        not isinstance(before, dict)
        or not isinstance(after, dict)
        or set(before) != cards
        or set(after) != cards
    ):
        raise Denied("REQUIRED MEMORY CHECK: eight-GPU baseline/final samples missing")


def check_no_existing_listener(config):
    # Called only under the real lease; never terminate an unknown registration.
    for process in Path("/proc").iterdir():
        if not process.name.isdigit():
            continue
        try:
            executable = (process / "exe").resolve()
            if executable.name in ("Runner.Listener", "Runner.Worker") and str(
                executable
            ).startswith(config["runner_root"] + "/"):
                raise Denied("existing Listener must drain before finite admission")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue


def owner_alive(state):
    try:
        data = (
            Path(f"/proc/{state['owner_pid']}/stat")
            .read_text()
            .rsplit(") ", 1)[1]
            .split()
        )
        return data[0] not in ("Z", "X") and int(data[19]) == state["owner_start"]
    except (OSError, ValueError, IndexError):
        return False


def child_state(path, cycle):
    state = read_root_json(path)
    if (
        state.get("cycle_id") != cycle
        or state.get("cleanup_complete")
        or not owner_alive(state)
    ):
        raise Denied("owner gone, cleaned cycle or stale start barrier")
    if (os.getpid(), process_identity(os.getpid())[1]) != (
        state.get("listener_pid"),
        state.get("listener_start"),
    ):
        # Before root records identity, only wait; never execute a payload.
        return state, False
    return state, True


def listener_child(path, config_path, cycle):
    """Unprivileged child cannot cross a stale/dead-owner start barrier."""
    if os.geteuid() == 0 or os.geteuid() != pwd.getpwnam("ghrunner").pw_uid:
        raise Denied("Listener payload must run as ghrunner, never root")
    while True:
        state, recorded = child_state(path, cycle)
        if time.monotonic() >= state["prep_deadline"]:
            raise Denied("root start barrier was never released within allowance")
        if recorded and Path(state["barrier"]).exists():
            break
        time.sleep(0.1)
    # This second check closes owner loss or completed recovery after the wait.
    state, recorded = child_state(path, cycle)
    if not recorded:
        raise Denied("start barrier belongs to another child")
    if state.get("fixture"):
        code = (
            "import os,signal,socket,time; "
            "signal.signal(signal.SIGTERM,signal.SIG_IGN); "
            "s=socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM); "
            "p=os.environ['NOTIFY_SOCKET']; "
            "s.connect('\\0'+p[1:] if p.startswith('@') else p); "
            "s.send(b'READY=1'); s.close(); time.sleep(20)"
        )
        os.execv(sys.executable, [sys.executable, "-c", code])
    config = read_root_json(config_path)
    if hashlib.sha256(config_path.read_bytes()).hexdigest() != state.get(
        "config_sha256"
    ):
        raise Denied("protected config changed before Listener exec")
    temporary_expiry(config, datetime.now(timezone.utc))
    check_hook_env(config)
    root = Path(config["runner_root"])
    executable = root / "bin" / "Runner.Listener"
    if hashlib.sha256(executable.read_bytes()).hexdigest() != config["listener_sha256"]:
        raise Denied("Listener changed after admission")
    # Recheck immediately before exec; absent owner never grants a new claim.
    child_state(path, cycle)
    env = os.environ.copy()
    env["ACTIONS_RUNNER_HOOK_JOB_STARTED"] = config["started_hook"]
    env["ACTIONS_RUNNER_HOOK_JOB_COMPLETED"] = config["completed_hook"]
    path_file = root / ".path"
    if path_file.exists():
        env["PATH"] = path_file.read_text().strip()
    os.chdir(root)
    os.execve(
        str(executable),
        [str(executable), "run", "--once", "--startuptype", "service"],
        env,
    )


def finite_cycle(
    config,
    boundary,
    *,
    now=lambda: datetime.now(timezone.utc),
    monotonic=time.monotonic,
    sleep=time.sleep,
):
    """One finite admission/execution cycle; boundary owns only installed OS seams.

    Returning wait never starts a Listener. Lease remains held on any uncertain
    cleanup. The boundary interface is the small set of existing holder/systemd
    calls to wire, not a queue broker or second resource lock.
    """
    decision = calendar_ready(config, now())
    if not decision.ready:
        return {"status": "wait", "earliest": decision.earliest_start_utc.isoformat()}
    state = boundary.acquire(config)
    acquired = state.get("envelope_started", monotonic())
    state.update(
        profile=config["profile"],
        registration_id=config["registration_id"],
        margin_seconds=config["margin_seconds"],
        cleanup_seconds=config["cleanup_seconds"],
        prep_deadline=acquired + config["prep_seconds"],
        execution_deadline=acquired + config["prep_seconds"] + config["job_seconds"],
        release_deadline=acquired + decision.occupancy_seconds,
        unit_spawned=False,
        cleanup_complete=False,
    )
    boundary.save(state)
    try:
        if not calendar_ready(config, now()).ready:
            return {"status": "wait", "reason": "calendar changed during lease wait"}
        # The last check must precede the very first Listener instruction.
        if not calendar_ready(config, now()).ready:
            return {"status": "wait", "reason": "calendar changed before Listener"}
        if monotonic() >= state["prep_deadline"]:
            return {
                "status": "wait",
                "reason": "lock wait consumed the cycle allowance; reacquire a fresh cycle",
            }
        boundary.spawn_once(state)
        while True:
            current = boundary.load()
            deadline = min(
                current.get("job_deadline", state["prep_deadline"]),
                state["execution_deadline"],
            )
            code = boundary.poll()
            if code is not None:
                return {"status": "completed", "listener_exit": code}
            if monotonic() >= deadline:
                boundary.stop_owned()
                return {"status": "timed_out"}
            sleep(min(0.5, max(0.0, deadline - monotonic())))
    finally:
        # Never release in a broad finally before cleanup is established.
        # A cleanup exception deliberately leaves the existing holder locked.
        boundary.cleanup()
        if not boundary.load().get("cleanup_complete"):
            raise Denied("cleanup unknown; retain the existing lease")
        boundary.finish_owner()


def outer(path: Path):
    from linux_boundary import LinuxBoundary

    config = load_profile(path)
    require_runtime_seams(config)
    # Foreground service loop only while calendar says wait: no lease, Listener,
    # GPU/container queries or GitHub claim. --once runs exactly one cycle.
    while True:
        boundary = LinuxBoundary(config)
        result = finite_cycle(config, boundary)
        print(json.dumps(result), flush=True)
        if result["status"] != "wait":
            # timed_out returns only after finite_cycle's proven cleanup and
            # finish_owner. Allow Restart=on-success to admit a fresh cycle;
            # this service exit does not change the GitHub job's conclusion.
            return (
                0
                if result["status"] == "timed_out" or result.get("listener_exit") == 0
                else 1
            )
        if boundary.state:
            # Acquired, then calendar changed: owner must exit so its holder
            # releases after cleanup. A service restart can wait outside lease.
            return 0
        time.sleep(30)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=[
            "run",
            "verify-started",
            "recover",
            "check-installation",
            "listener-child",
            "probe",
            "fixture-owner",
        ],
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--state", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--cycle")
    parser.add_argument(
        "--memory",
        action="store_true",
        help="probe only: read VRAM under its own lease, no GPU workload",
    )
    args = parser.parse_args()
    if args.command == "listener-child":
        listener_child(args.state, args.config, args.cycle)
        return 0
    if os.geteuid() != 0:
        raise Denied(
            "installed entry requires root; Listener payload must remain ghrunner"
        )
    if args.command == "recover":
        recover(args.state)
    elif args.command == "verify-started":
        print(verify_started(args.config))
    elif args.command == "check-installation":
        require_runtime_seams(load_profile(args.config))
    elif args.command in ("probe", "fixture-owner"):
        from linux_boundary import fixture_owner, qualification_probe

        if args.command == "probe":
            qualification_probe(args.state, args.receipt, memory=args.memory)
        else:
            fixture_owner(args.config)
    else:
        return outer(args.config)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Denied, OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(f"FAIL CLOSED: {error}", file=sys.stderr)
        raise SystemExit(78)
