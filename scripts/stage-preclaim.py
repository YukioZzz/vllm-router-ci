#!/usr/bin/env python3
"""Stage managed preclaim source; never change services, profiles or receipts."""

import argparse
import hashlib
import json
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "github-actions/preclaim"
FILES = (
    "lifecycle.py",
    "linux_boundary.py",
    "calendar_policy.py",
    "amd-ci-hold-host-lease",
)


def stage(releases: Path) -> Path:
    # Read once: the manifest must describe exactly the bytes written below.
    content = {name: (SOURCE / name).read_bytes() for name in FILES}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in content.items()}
    manifest = json.dumps(hashes, sort_keys=True, indent=2) + "\n"
    identity = hashlib.sha256(manifest.encode()).hexdigest()
    destination = releases / identity
    # No overwrite or in-place upgrade, including a previous partial stage.
    # A failed stage has no release.json and must never be activated.
    destination.mkdir(mode=0o755)
    # Listener children run as ghrunner; a root umask of 077 must not hide code.
    destination.chmod(0o755)
    for name, data in content.items():
        target = destination / name
        target.write_bytes(data)
        target.chmod(0o555 if name == "amd-ci-hold-host-lease" else 0o444)
    pending = destination / ".release.json.tmp"
    pending.write_text(manifest, encoding="utf-8")
    pending.chmod(0o444)
    pending.rename(destination / "release.json")
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "releases", type=Path, help="existing inactive release directory"
    )
    args = parser.parse_args()
    try:
        print(stage(args.releases.resolve(strict=True)))
    except OSError as exc:
        parser.exit(1, f"staging failed; no activation performed: {exc}\n")


if __name__ == "__main__":
    main()
