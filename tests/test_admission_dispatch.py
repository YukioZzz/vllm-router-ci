"""Exercise the installed entrypoint with only its lease implementations replaced."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class AdmissionDispatchTest(unittest.TestCase):
    def test_modes_and_export_propagation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            calls = root / "calls"
            for name, body in {
                "acquire": f'echo "exclusive:$1" >> {calls}',
                "ready": f'echo "ready:$1" >> {calls}',
                "shared": f'echo "shared:$AMD_CI_NODES:$AMD_CI_GPU_COUNT" >> {calls}\nexport AMD_CI_GPU_LEASE=test-grant',
            }.items():
                path = root / name
                path.write_text("#!/bin/bash\n" + body + "\n")
                path.chmod(0o755)
            source = (ROOT / "buildkite/pre-command").read_text()
            for old, new in (
                ("/usr/local/sbin/vllm-router-rocm-acquire-cluster-lease", "acquire"),
                ("/usr/local/sbin/vllm-router-rocm-wait-ready", "ready"),
                ("/usr/local/lib/amd-ci/buildkite/shared-gpu-pre-command", "shared"),
            ):
                source = source.replace(old, str(root / new))
            hook = root / "hook"
            hook.write_text(source)
            env = {k: v for k, v in os.environ.items() if not k.startswith("AMD_CI_")}
            for inputs, expected in (
                ({}, ["exclusive:2", "ready:2"]),
                ({"AMD_CI_NODES": "1"}, ["exclusive:1", "ready:1"]),
                ({"AMD_CI_NODES": "1", "AMD_CI_GPU_COUNT": "2"}, ["shared:1:2"]),
                (
                    {
                        "AMD_CI_NODES": "2",
                        "AMD_CI_GPU_COUNT": "1",
                        "AMD_CI_EXCLUSIVE": "false",
                    },
                    ["shared:2:1"],
                ),
                (
                    {
                        "AMD_CI_NODES": "1",
                        "AMD_CI_GPU_COUNT": "2",
                        "AMD_CI_EXCLUSIVE": "true",
                    },
                    ["exclusive:1", "ready:1"],
                ),
            ):
                with self.subTest(inputs=inputs):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(
                        check=False,
                        args=[
                            "bash",
                            "-c",
                            f'source {hook}; printf "%s" "${{AMD_CI_GPU_LEASE:-none}}"',
                        ],
                        env={**env, **inputs},
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(calls.read_text().splitlines(), expected)
                    self.assertEqual(
                        result.stdout,
                        "test-grant" if expected[0].startswith("shared") else "none",
                    )
            for inputs in (
                {"AMD_CI_EXCLUSIVE": "invalid"},
                {"AMD_CI_EXCLUSIVE": "false"},
                {"AMD_CI_GPU_COUNT": "1"},
                {"AMD_CI_NODES": "1", "AMD_CI_GPU_COUNT": ""},
                {"AMD_CI_NODES": "1", "AMD_CI_GPU_COUNT": "65"},
                {"AMD_CI_NODES": "1", "AMD_CI_GPU_COUNT": "01"},
                {"AMD_CI_NODES": "3"},
                {"AMD_CI_GPU_LEASE": "/foreign/grant"},
                {"AMD_CI_JOB_LEASE": "/foreign/job"},
            ):
                with self.subTest(inputs=inputs):
                    calls.unlink(missing_ok=True)
                    result = subprocess.run(
                        check=False,
                        args=["bash", str(hook)],
                        env={**env, **inputs},
                        capture_output=True,
                        timeout=5,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(calls.exists())

    def test_exclusive_completion_needs_no_shared_runtime(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("AMD_CI_")}
        result = subprocess.run(
            check=False,
            args=["bash", str(ROOT / "buildkite/pre-exit")],
            env=env,
            capture_output=True,
            timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
