"""Mocked tests for scripts/vault_push_helper.py and bootstrapper behavior.

No real credentials are used anywhere in this module.
"""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import vault_push_helper as vph  # noqa: E402

BOOTSTRAP_PATH = SCRIPTS / "bootstrap_secrets_once.py"
FAKE_CREDENTIALS = {
    "INSTABOX_HOST": "fake-host.invalid",
    "INSTABOX_PORT": "2222",
    "INSTABOX_SSH_KEY": "-----BEGIN FAKE KEY-----\nnot-a-real-key\n-----END FAKE KEY-----",
    "GH_DISPATCH_TOKEN": "fake-gh-dispatch-token",
    "WATCHDOG_TOKEN": "fake-watchdog-token",
}


class FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class FakeRunner:
    """Records every command and returns canned results."""

    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler

    def __call__(self, argv, **kwargs):
        call = {"argv": [str(item) for item in argv], "kwargs": dict(kwargs)}
        self.calls.append(call)
        if self.handler is not None:
            result = self.handler(call["argv"], call["kwargs"])
            if isinstance(result, FakeCompleted):
                return result
            if isinstance(result, tuple):
                return FakeCompleted(*result)
            return FakeCompleted(0, "", "")
        return FakeCompleted(0, "", "")


class TestRedactionAndEnv(unittest.TestCase):
    def test_redact_hides_secret_values_and_handles_overlap(self):
        text = "token=abcdef host=abc other=plain"
        out = vph.redact(text, ["abc", "abcdef"])
        self.assertNotIn("abcdef", out)
        self.assertNotIn("abc", out)
        self.assertIn("[REDACTED]", out)
        self.assertIn("plain", out)

    def test_preflight_status_never_prints_values(self):
        status = vph.preflight_status(
            required=("WATCHDOG_TOKEN", "GH_DISPATCH_TOKEN"),
            env={
                "WATCHDOG_TOKEN": "fake-watchdog-token",
                "GH_DISPATCH_TOKEN": "fake-gh-dispatch-token",
            },
            secret_names=[],
            repo="owner/repo",
        )
        self.assertTrue(status["ok"])
        self.assertEqual(status["statuses"]["WATCHDOG_TOKEN"], "present")
        dumped = json.dumps(status)
        self.assertNotIn("fake-watchdog-token", dumped)
        self.assertNotIn("fake-gh-dispatch-token", dumped)

    def test_sanitize_env_removes_secret_like_variables(self):
        clean = vph.sanitize_env(
            {
                "PATH": "/usr/bin",
                "WATCHDOG_TOKEN": "fake-watchdog-token",
                "GH_TOKEN": "fake-gh-token",
                "INSTABOX_SSH_KEY": "fake-key",
                "AWS_SECRET_ACCESS_KEY": "fake-aws",
                "HOME": "/home/tester",
            }
        )
        self.assertEqual(clean.get("PATH"), "/usr/bin")
        self.assertEqual(clean.get("HOME"), "/home/tester")
        for forbidden in (
            "WATCHDOG_TOKEN",
            "GH_TOKEN",
            "INSTABOX_SSH_KEY",
            "AWS_SECRET_ACCESS_KEY",
        ):
            self.assertNotIn(forbidden, clean)


class TestGhSecretStdin(unittest.TestCase):
    def test_gh_secret_set_value_goes_over_stdin_not_argv(self):
        runner = FakeRunner()
        value = "fake-stdin-secret-value"
        result = vph.run_command(
            ["gh", "secret", "set", "WATCHDOG_TOKEN", "--repo", "owner/repo"],
            input_text=value,
            env={"PATH": "/usr/bin", "WATCHDOG_TOKEN": value},
            runner=runner,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(len(runner.calls), 1)
        call = runner.calls[0]
        self.assertEqual(call["kwargs"]["input"], value)
        self.assertNotIn(value, " ".join(call["argv"]))
        self.assertNotIn(value, " ".join(result["argv"]))
        # Child environment is sanitized.
        self.assertNotIn("WATCHDOG_TOKEN", call["kwargs"]["env"])


class TestPreflightStatusCodes(unittest.TestCase):
    def test_403_and_404_blockers_are_reported_without_values(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            for stderr, expected in (
                ("HTTP 403: Resource not accessible", "403"),
                ("HTTP 404: Not Found", "404"),
            ):
                with self.subTest(expected=expected):
                    runner = FakeRunner(lambda argv, kwargs, e=stderr: (1, "", e))
                    status = vph.preflight_status(
                        required=("INSTABOX_HOST", "WATCHDOG_TOKEN"),
                        env={},
                        repo="owner/repo",
                        lister=runner,
                        repo_root=root,
                    )
                    self.assertFalse(status["ok"])
                    self.assertEqual(status["overall"], expected)
                    self.assertEqual(status["statuses"]["INSTABOX_HOST"], expected)
                    self.assertEqual(status["missing"], ["INSTABOX_HOST", "WATCHDOG_TOKEN"])


class TestRollbackReporting(unittest.TestCase):
    def _make_cloud(self, raw: str) -> Path:
        cloud = Path(raw) / "cloud"
        (cloud / ".git").mkdir(parents=True)
        (cloud / "deploy" / "instabox").mkdir(parents=True)
        (cloud / "deploy" / "instabox" / "run_session.sh").write_text(
            "#!/usr/bin/env bash\n", encoding="utf-8"
        )
        return cloud

    def test_partial_failure_records_rollback_steps(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "repo"
            root.mkdir()
            cloud = self._make_cloud(raw)

            def handler(argv, kwargs):
                if "rev-parse" in argv and "HEAD" in argv:
                    if str(cloud) in argv:
                        return FakeCompleted(0, "old-cloud-sha\n", "")
                    return FakeCompleted(0, "new-repo-sha\n", "")
                return FakeCompleted(0, "", "")

            runner = FakeRunner(handler)
            spawn_calls = []

            def spawner(argv, cwd, env):
                spawn_calls.append({"argv": list(argv), "cwd": str(cwd), "env": dict(env)})
                return 4242

            probe_values = iter([10, 10, 10, 10])

            result = vph.push_rollout(
                root,
                repo="owner/repo",
                branch="v2.0-autonomy",
                cloud_root=cloud,
                env=dict(FAKE_CREDENTIALS),
                runner=runner,
                spawner=spawner,
                telemetry_probe=lambda: next(probe_values, 10),
                sleep_fn=lambda seconds: None,
                telemetry_wait_seconds=0.0,
            )

            self.assertFalse(result["ok"])
            self.assertEqual(result["failed_stage"], "verify_telemetry")
            self.assertEqual(len(spawn_calls), 1)
            joined = "\n".join(result["rollback"])
            self.assertIn("old-cloud-sha", joined)
            self.assertIn("stop the restarted runner", joined)
            self.assertIn("new-repo-sha", joined)
            self.assertIn("revert", joined)
            self.assertNotIn("--force", joined)
            # No force-push flag appears in any git push call.
            for call in runner.calls:
                if "push" in call["argv"]:
                    self.assertFalse(
                        any(flag in call["argv"] for flag in vph.FORCE_PUSH_FLAGS)
                    )

    def test_successful_rollout_verifies_telemetry_growth(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "repo"
            root.mkdir()
            cloud = self._make_cloud(raw)
            runner = FakeRunner(
                lambda argv, kwargs: FakeCompleted(0, "new-repo-sha\n", "")
                if "rev-parse" in argv and str(cloud) not in argv
                else FakeCompleted(0, "old-cloud-sha\n", "")
                if "rev-parse" in argv
                else FakeCompleted(0, "", "")
            )
            probe_values = iter([5, 7])

            result = vph.push_rollout(
                root,
                repo="owner/repo",
                cloud_root=cloud,
                env=dict(FAKE_CREDENTIALS),
                runner=runner,
                spawner=lambda argv, cwd, env: 1,
                telemetry_probe=lambda: next(probe_values, 7),
                sleep_fn=lambda seconds: None,
                telemetry_wait_seconds=0.0,
            )
            self.assertTrue(result["ok"])
            self.assertEqual(result["failed_stage"] if "failed_stage" in result else None, None)
            self.assertEqual(result["rollback"], [])
            telemetry = [s for s in result["stages"] if s["stage"] == "verify_telemetry"][0]
            self.assertEqual(telemetry["growth"], 2)

    def test_preflight_missing_aborts_before_push(self):
        runner = FakeRunner(lambda argv, kwargs: (1, "", "HTTP 403 blocked"))
        result = vph.push_rollout(
            ROOT,
            repo="owner/repo",
            env={},
            runner=runner,
            spawner=lambda argv, cwd, env: 1,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_stage"], "preflight")
        self.assertEqual(result["rollback"], [])
        self.assertEqual(
            set(result["preflight"]["missing"]), set(vph.REQUIRED_CREDENTIALS)
        )
        # Only the preflight probe ran; nothing was pushed.
        self.assertFalse(any("push" in call["argv"] for call in runner.calls))


class TestHelperContract(unittest.TestCase):
    def test_helper_has_only_status_and_push_and_no_secret_import_or_self_destruct(self):
        source = (SCRIPTS / "vault_push_helper.py").read_text(encoding="utf-8")
        self.assertIn("--status", source)
        self.assertIn("--push", source)
        for forbidden in (
            "import getpass",
            "getpass.getpass",
            "def self_destruct",
            "def wipe_and_unlink",
            "gh secret set",
            "input_file",
        ):
            self.assertNotIn(forbidden, source)

    def test_bootstrap_script_is_absent_and_not_tracked(self):
        self.assertFalse(
            BOOTSTRAP_PATH.exists(),
            "temporary bootstrap script must not exist on disk",
        )
        tracked = vph.run_command(
            ["git", "-C", str(ROOT), "ls-files", "--error-unmatch",
             "scripts/bootstrap_secrets_once.py"]
        )
        self.assertFalse(tracked["ok"], "bootstrap script must never be tracked")


@unittest.skipUnless(
    BOOTSTRAP_PATH.exists(),
    "temporary bootstrap script already self-destructed",
)
class BootstrapSandboxTest(unittest.TestCase):
    """Exercised while the one-shot bootstrapper exists; sandbox copies only."""

    def _make_sandbox(self, raw: str):
        base = Path(raw)
        repo = base / "repo"
        scripts = repo / "scripts"
        scripts.mkdir(parents=True)
        (scripts / "vault_push_helper.py").write_text(
            (SCRIPTS / "vault_push_helper.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        bootstrap = scripts / "bootstrap_secrets_once.py"
        bootstrap.write_text(
            BOOTSTRAP_PATH.read_text(encoding="utf-8"), encoding="utf-8"
        )
        spec = importlib.util.spec_from_file_location("sandbox_bootstrap", bootstrap)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return base, repo, bootstrap, module

    def test_bootstrap_pushes_over_stdin_and_self_destructs(self):
        with tempfile.TemporaryDirectory() as raw:
            base, repo, bootstrap, module = self._make_sandbox(raw)
            input_file = base / "creds.json"
            input_file.write_text(
                json.dumps(FAKE_CREDENTIALS), encoding="utf-8"
            )
            stage_dir = base / "staged"
            runner = FakeRunner()
            captured = []

            def writer(payload, secrets):
                text = vph.redact(json.dumps(payload, sort_keys=True), secrets)
                captured.append(text)

            summary = module.run_bootstrap(
                str(input_file),
                repo="owner/repo",
                script_path=bootstrap,
                runner=runner,
                prompt_fn=lambda prompt: "",
                env={},
                stage_dir=stage_dir,
                preflight_fn=lambda **kwargs: {
                    "ok": True,
                    "statuses": {name: "present" for name in FAKE_CREDENTIALS},
                    "overall": "present",
                    "missing": [],
                },
                push_fn=lambda key_path: {"ok": True, "key_path": key_path},
                delete_self=True,
                summary_writer=writer,
            )
            self.assertTrue(summary["ok"])
            # Self-destruct removed the sandbox bootstrapper.
            self.assertFalse(bootstrap.exists())
            # Temporary input file was wiped and deleted.
            self.assertFalse(input_file.exists())
            # Every gh secret set call used stdin and never argv.
            gh_calls = [c for c in runner.calls if c["argv"][:3] == ["gh", "secret", "set"]]
            self.assertEqual(len(gh_calls), len(FAKE_CREDENTIALS))
            for call in gh_calls:
                name = call["argv"][3]
                value = FAKE_CREDENTIALS[name]
                self.assertEqual(call["kwargs"]["input"], value)
                self.assertNotIn(value, " ".join(call["argv"]))
            for name in FAKE_CREDENTIALS:
                self.assertTrue(summary["secrets_set"][name]["stdin_only"])
            # Redacted summary never contains a fake credential value.
            joined = "\n".join(captured)
            for value in FAKE_CREDENTIALS.values():
                self.assertNotIn(value, joined)
            # SSH key staged outside the repo.
            self.assertTrue(summary["actions"]["ssh_key"]["outside_repo"])
            staged_key = stage_dir / "instabox_ed25519"
            self.assertTrue(staged_key.exists())
            # Summary written before self-destruct.
            self.assertIn("self_destruct", summary["actions"])

    def test_bootstrap_aborts_before_self_destruct_when_credentials_missing(self):
        with tempfile.TemporaryDirectory() as raw:
            base, repo, bootstrap, module = self._make_sandbox(raw)
            input_file = base / "partial_creds.txt"
            input_file.write_text("INSTABOX_HOST=fake-host.invalid\n", encoding="utf-8")
            captured = []

            summary = module.run_bootstrap(
                str(input_file),
                repo="owner/repo",
                script_path=bootstrap,
                runner=FakeRunner(),
                prompt_fn=lambda prompt: "",
                env={},
                stage_dir=base / "staged",
                delete_self=True,
                summary_writer=lambda payload, secrets: captured.append(payload),
            )
            self.assertFalse(summary["ok"])
            self.assertTrue(summary["aborted"])
            self.assertIn("INSTABOX_SSH_KEY", summary["missing"])
            # Bootstrapper still exists because setup was incomplete.
            self.assertTrue(bootstrap.exists())
            # Input file cleanup still happened.
            self.assertFalse(input_file.exists())
            # Missing report contains only names, never values.
            dumped = json.dumps(captured)
            self.assertNotIn("fake-host.invalid", dumped)


if __name__ == "__main__":
    unittest.main()
