"""Tests for Safe Verifier Provisioner & Allowlist Gate."""

from __future__ import annotations

import json
import subprocess
import sys
import time
import unittest
from pathlib import Path

from core.verifier_provisioner import VerifierProvisioner, detect_skipped_unavailable


def make_manifest(root: Path) -> Path:
    manifest = {
        "version": 1,
        "entries": [
            {
                "oracle_name": "demo-auto",
                "tier": "auto_python",
                "package_or_toolchain": "demoauto",
                "pinned_version": "1.2.3",
                "min_free_disk_mb": 1,
                "health_check_cmd": 'python -c "print(\'ok\')"',
                "trust_status": "pinned_oracle",
                "estimated_disk_mb": 10,
                "timeout_seconds": 30,
                "safety_buffer_mb": 1,
                "cooldown_seconds": 10,
            },
            {
                "oracle_name": "demo-gated",
                "tier": "gated_system",
                "package_or_toolchain": "demo-gated-tool",
                "pinned_version": "9.9.9",
                "min_free_disk_mb": 1000,
                "health_check_cmd": "demo-gated --version",
                "trust_status": "pinned_oracle",
                "estimated_disk_mb": 4096,
                "timeout_seconds": 30,
                "safety_buffer_mb": 1,
                "cooldown_seconds": 10,
            },
        ],
    }
    path = root / "config" / "verifier_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return path


class VerifierProvisionerTests(unittest.TestCase):
    def test_threshold_detection_from_mocked_telemetry(self) -> None:
        records = [
            {"record_type": "oracle", "oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": "t1"},
            {"record_type": "oracle", "oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": "t2"},
            {"record_type": "oracle", "oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": "t3"},
            {"record_type": "oracle", "oracle_name": "demo-auto", "status": "available", "task_id": "t4"},
        ]
        result = detect_skipped_unavailable(records, oracle_name="demo-auto", threshold=3)
        self.assertTrue(result["met"])
        self.assertEqual(result["distinct_tasks"], 3)
        self.assertEqual(result["skipped_count"], 3)

    def test_auto_python_install_in_isolated_venv(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = make_manifest(root)
            venv = root / ".venv"
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=300)
            provisioner = VerifierProvisioner(
                repo_root=root,
                manifest_path=manifest_path,
                venv_path=venv,
                telemetry_path=root / "cycle_telemetry.jsonl",
                state_dir=root / "state",
                emergency_inbox=root / "emergency_inbox",
                dry_run=False,
            )
            # Mock installer to avoid network while exercising venv path.
            provisioner.installer = lambda entry, python, timeout: {
                "ok": True,
                "reason": "mock_installed",
                "returncode": 0,
                "duration_seconds": 0.01,
            }
            # Seed telemetry demand.
            (root / "cycle_telemetry.jsonl").write_text(
                "\n".join(
                    json.dumps({"oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": f"t{i}"})
                    for i in range(3)
                )
                + "\n",
                encoding="utf-8",
            )
            result = provisioner.provision("demo-auto")
            self.assertEqual(result["status"], "available")
            self.assertTrue(provisioner.is_available("demo-auto"))
            events = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("verifier_provision_attempt", events)
            self.assertIn("verifier_provision_success", events)

    def test_disk_guard_blocks_install(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = make_manifest(root)
            venv = root / ".venv"
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=300)
            provisioner = VerifierProvisioner(
                repo_root=root,
                manifest_path=manifest_path,
                venv_path=venv,
                telemetry_path=root / "cycle_telemetry.jsonl",
                state_dir=root / "state",
                emergency_inbox=root / "emergency_inbox",
                dry_run=False,
            )
            provisioner.disk_checker = lambda path: 0.0
            (root / "cycle_telemetry.jsonl").write_text(
                "\n".join(
                    json.dumps({"oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": f"t{i}"})
                    for i in range(3)
                )
                + "\n",
                encoding="utf-8",
            )
            result = provisioner.provision("demo-auto")
            self.assertEqual(result["status"], "disk_guard_blocked")
            events = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("verifier_disk_guard_blocked", events)

    def test_gated_and_unlisted_route_to_inbox_without_shell(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = make_manifest(root)
            provisioner = VerifierProvisioner(
                repo_root=root,
                manifest_path=manifest_path,
                telemetry_path=root / "cycle_telemetry.jsonl",
                state_dir=root / "state",
                emergency_inbox=root / "emergency_inbox",
                dry_run=False,
            )
            (root / "cycle_telemetry.jsonl").write_text(
                "\n".join(
                    json.dumps({"oracle_name": "demo-gated", "status": "skipped_unavailable", "task_id": f"t{i}"})
                    for i in range(3)
                )
                + "\n",
                encoding="utf-8",
            )

            original_run = subprocess.run

            def blocked_run(*args, **kwargs):
                raise AssertionError("shell execution attempted")

            subprocess.run = blocked_run
            try:
                gated_result = provisioner.provision("demo-gated")
                unlisted_result = provisioner.provision("not-listed")
            finally:
                subprocess.run = original_run

            self.assertEqual(gated_result["status"], "escalated")
            self.assertEqual(unlisted_result["status"], "escalated")
            self.assertTrue(Path(gated_result["path"]).is_file())
            self.assertTrue(Path(unlisted_result["path"]).is_file())
            events = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("verifier_escalated_to_inbox", events)

    def test_cooldown_and_rollback_on_failed_install(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = make_manifest(root)
            venv = root / ".venv"
            subprocess.run([sys.executable, "-m", "venv", str(venv)], check=True, timeout=300)
            provisioner = VerifierProvisioner(
                repo_root=root,
                manifest_path=manifest_path,
                venv_path=venv,
                telemetry_path=root / "cycle_telemetry.jsonl",
                state_dir=root / "state",
                emergency_inbox=root / "emergency_inbox",
                dry_run=False,
            )
            provisioner.installer = lambda entry, python, timeout: {
                "ok": False,
                "reason": "simulated_failure",
                "returncode": 1,
            }
            (root / "cycle_telemetry.jsonl").write_text(
                "\n".join(
                    json.dumps({"oracle_name": "demo-auto", "status": "skipped_unavailable", "task_id": f"t{i}"})
                    for i in range(3)
                )
                + "\n",
                encoding="utf-8",
            )
            result = provisioner.provision("demo-auto")
            self.assertEqual(result["status"], "failed")
            self.assertTrue(provisioner.cooldown_active("demo-auto"))
            events = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8")
            self.assertIn("verifier_provision_failed", events)

    def test_manifest_tampering_protected(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest_path = make_manifest(root)
            provisioner = VerifierProvisioner(
                repo_root=root,
                manifest_path=manifest_path,
                telemetry_path=root / "cycle_telemetry.jsonl",
                state_dir=root / "state",
                emergency_inbox=root / "emergency_inbox",
                dry_run=False,
            )
            self.assertTrue(provisioner.manifest_protected())
            from engines.oracle_guard import NoTestTamperingOracleGuard

            guard = NoTestTamperingOracleGuard()
            decision = guard.check_write(manifest_path)
            self.assertTrue(decision["blocked"])
            with self.assertRaises(PermissionError):
                provisioner.save_manifest()


if __name__ == "__main__":
    unittest.main()
