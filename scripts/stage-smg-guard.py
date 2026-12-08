#!/usr/bin/env python3
"""Stage a guard-only upgrade of the qualified legacy SMG host entry.

This is an operator migration of an external installed package, not a second
lifecycle implementation. It never changes services, registrations or receipts.
"""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

EXPECTED = {
    "lifecycle.py": "8130d4f0a45f2ebdb1a75acf44ac91eb0859888e33d0c0b884f013f5e67ba832",
    "linux_boundary.py": "fb83a002ac4a9e52d902461f165cb07c393c536eb7d827430c7abdfa9531550f",
    "amd-ci-hold-host-lease": "629c98f0967d28a6ec5d509c60822497099754531140cf2dc60638541588cd01",
    "calendar_policy.py": "e5af9b0d4da206fdb101644ea6d99bfad32009afb6c71751ca648fc8a30c231e",
}
PATCH = Path(__file__).resolve().parents[1] / "docs/upgrades/smg-preclaim-gate.patch"


def stage(source, releases):
    content = {}
    for name, expected in EXPECTED.items():
        data = (source / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError(
                f"unsupported installed SMG source: {name}; no upgrade staged"
            )
        content[name] = data
    # Work privately until every source hash and patch hunk has passed.
    with tempfile.TemporaryDirectory(dir=releases, prefix=".smg-guard-") as tmp:
        candidate = Path(tmp)
        for name, data in content.items():
            (candidate / name).write_bytes(data)
        subprocess.run(
            ["patch", "--batch", "--fuzz=0", "-p1", "-i", str(PATCH)],
            cwd=candidate,
            check=True,
        )
        subprocess.run(
            ["bash", "-n", str(candidate / "amd-ci-hold-host-lease")], check=True
        )
        hashes = {
            name: hashlib.sha256((candidate / name).read_bytes()).hexdigest()
            for name in content
        }
        manifest = json.dumps(hashes, indent=2, sort_keys=True) + "\n"
        destination = releases / hashlib.sha256(manifest.encode()).hexdigest()
        # Do not overwrite another release, including an incomplete attempt.
        destination.mkdir(mode=0o755)
        destination.chmod(0o755)
        for name in content:
            target = destination / name
            target.write_bytes((candidate / name).read_bytes())
            target.chmod(0o555 if name == "amd-ci-hold-host-lease" else 0o444)
        (destination / "release.json").write_text(manifest)
        (destination / "release.json").chmod(0o444)
    return destination


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source", type=Path, help="exact currently installed SMG package"
    )
    parser.add_argument("releases", type=Path, help="existing inactive release parent")
    args = parser.parse_args()
    try:
        print(
            stage(args.source.resolve(strict=True), args.releases.resolve(strict=True))
        )
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f"SMG staging failed; no service changed: {exc}\n")


if __name__ == "__main__":
    main()
