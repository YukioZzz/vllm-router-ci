"""CPU-only deployment boundary tests; all runner paths are temporary."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class SmgCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.legacy = self.root / "legacy"
        self.hooks = self.root / "hooks"
        self.hooks.mkdir()
        self.legacy.mkdir()
        self.calls = self.root / "calls"
        self.env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")
        for key in (
            "ACTIONS_RUNNER_HOOK_JOB_STARTED",
            "ACTIONS_RUNNER_HOOK_JOB_COMPLETED",
        ):
            self.env.pop(key, None)
        self.env["AMD_CI_DOCKER_HOOK"] = str(self.root / "docker-hook.js")
        Path(self.env["AMD_CI_DOCKER_HOOK"]).touch()
        for name in ("install", "touch", "chown", "chmod", "mv", "python3"):
            p = self.root / name
            p.write_text(f'#!/bin/bash\necho "{name}:$*" >> "{self.calls}"\n')
            p.chmod(0o755)

    def copy(self, name):
        text = (ROOT / name).read_text()
        text = text.replace("/opt/actions-runner/smg", str(self.legacy))
        text = text.replace("/opt/actions-runner/hooks", str(self.hooks))
        # Exercise the staging guard without requiring privileges in the test.
        text = text.replace("if (( EUID != 0 )); then", "if false; then")
        p = self.root / Path(name).name
        p.write_text(text)
        return p

    def runner(self, path):
        (path / "bin").mkdir(parents=True)
        listener = path / "bin/Runner.Listener"
        listener.write_text(
            f'#!/bin/bash\necho "Listener:$* require=$ACTIONS_RUNNER_REQUIRE_JOB_CONTAINER count=$AMD_CI_RUNNER_GPU_COUNT lease=${{AMD_CI_GPU_LEASE:-}}" >> "{self.calls}"\n'
        )
        listener.chmod(0o755)
        return str(path)

    def run_script(self, path, *args):
        return subprocess.run(
            ["bash", str(path), *args],
            env=self.env,
            text=True,
            capture_output=True,
            timeout=5,
        )

    def test_bootstrap_rejects_implicit_or_existing_configuration_without_writes(self):
        script = self.copy("shared/stage-host-coordination.sh")
        self.assertEqual(self.run_script(script).returncode, 2)
        self.assertFalse(self.calls.exists())
        env_file = self.legacy / ".env"
        env_file.write_text("ACTIONS_RUNNER_HOOK_JOB_STARTED=/existing/hook\n")
        before = env_file.read_bytes()
        result = self.run_script(script, "--initialize-smg-hooks")
        self.assertIn("existing SMG hooks", result.stderr)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(env_file.read_bytes(), before)
        env_file.write_text("UNCHANGED=value\n")
        hook = self.hooks / "job-started.sh"
        hook.write_text("existing hook\n")
        result = self.run_script(script, "--initialize-smg-hooks")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(hook.read_text(), "existing hook\n")
        self.assertFalse(self.calls.exists())

    def test_shared_entry_rejects_legacy_root_alias_and_child(self):
        script = self.copy("github-actions/shared-gpu-runner.sh")
        self.runner(self.legacy)
        alias = self.root / "alias"
        alias.symlink_to(self.legacy, target_is_directory=True)
        child = self.legacy / "child"
        self.runner(child)
        for path in (self.legacy, alias, child):
            with self.subTest(path=path):
                result = self.run_script(script, "1", str(path))
                self.assertEqual(result.returncode, 2)
                self.assertIn("separate runner root", result.stderr)
        self.assertFalse(self.calls.exists())

    def test_dedicated_runner_rejects_inherited_hooks_but_clean_runner_launches(self):
        script = self.copy("github-actions/shared-gpu-runner.sh")
        path = Path(self.runner(self.root / "dedicated"))
        for key in (
            "ACTIONS_RUNNER_HOOK_JOB_STARTED",
            "ACTIONS_RUNNER_HOOK_JOB_COMPLETED",
        ):
            with self.subTest(key=key):
                self.env[key] = "/existing/hook"
                self.assertEqual(self.run_script(script, "1", str(path)).returncode, 2)
                del self.env[key]
        env_file = path / ".env"
        for key in (
            "ACTIONS_RUNNER_HOOK_JOB_STARTED",
            "ACTIONS_RUNNER_HOOK_JOB_COMPLETED",
            "ACTIONS_RUNNER_CONTAINER_HOOKS",
        ):
            env_file.write_text(f"{key}=/existing/hook\n")
            self.assertEqual(self.run_script(script, "1", str(path)).returncode, 2)
        self.assertFalse(self.calls.exists())
        env_file.write_text("CUSTOM_SETTING=value\n")
        result = self.run_script(script, "1", str(path))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.calls.read_text(), "Listener:run --once require=true count=1 lease=\n"
        )
        self.assertEqual(env_file.read_text(), "CUSTOM_SETTING=value\n")


if __name__ == "__main__":
    unittest.main()
