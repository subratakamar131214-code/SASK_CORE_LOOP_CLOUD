"""Tests for circuit breaker, atomic state, and recovery-gap handling."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
for extra in (ROOT, SCRIPTS):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from core import relay_state as rs  # noqa: E402
import relay_loop  # noqa: E402
import relay_watchdog  # noqa: E402

T0 = datetime(2026, 12, 26, 0, 0, 0, tzinfo=timezone.utc)
FAKE_API_KEY = "ibk_fake_key_1234567890abcdef"


class FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = ""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class TestInstaboxCircuitBreaker(unittest.TestCase):
    def _expired_github_state(self):
        return rs.try_acquire(
            rs.default_state(T0),
            "github_actions",
            now=T0,
            shift_seconds=rs.GITHUB_SHIFT_SECONDS,
            lease_seconds=900,
        )["state"]

    def _trip_breaker(self, probe):
        state = self._expired_github_state()
        moment = T0 + timedelta(seconds=901)
        for _ in range(rs.CIRCUIT_BREAKER_THRESHOLD):
            state, decision = rs.watchdog_decide(
                state, now=moment, instabox_probe=lambda: probe
            )
            self.assertEqual(decision["action"], "dispatch_github")
            moment += timedelta(seconds=901)
        return state, decision, moment - timedelta(seconds=901)

    def test_three_auth_failures_open_circuit_with_backoff(self) -> None:
        for code, expected in (
            ("revoked_key", "revoked_key"),
            ("not_logged_in", "not_logged_in"),
            ("suspended", "suspended"),
            ("probe_timeout", "wake_timeout"),
        ):
            with self.subTest(code=code):
                state, decision, last_fail = self._trip_breaker(
                    {"ok": False, "code": code}
                )
                self.assertTrue(state["instabox_circuit_open"])
                self.assertEqual(state["instabox_consecutive_failures"], 3)
                self.assertEqual(
                    state["instabox_retry_after"],
                    rs.to_iso(last_fail + timedelta(seconds=900)),
                )
                self.assertEqual(state["instabox_circuit_backoff_seconds"], 900)
                self.assertEqual(state["instabox_last_failure_code"], expected)
                self.assertEqual(state["active_runner"], "github_actions")
                self.assertTrue(decision["instabox_circuit_open"])
                self.assertEqual(decision["failure_code"], expected)
                self.assertEqual(decision["reason"], "instabox_circuit_open")

        # 409 machine_cooldown also counts as a consecutive failure.
        state = self._expired_github_state()
        moment = T0 + timedelta(seconds=901)
        for _ in range(3):
            state, decision = rs.watchdog_decide(
                state,
                now=moment,
                instabox_probe=lambda: {
                    "ok": False,
                    "code": "machine_cooldown",
                    "retry_after_seconds": 300,
                },
            )
            moment += timedelta(seconds=901)
        self.assertEqual(state["instabox_consecutive_failures"], 3)
        self.assertTrue(state["instabox_circuit_open"])
        self.assertEqual(state["instabox_last_failure_code"], "machine_cooldown")

    def test_backoff_doubles_and_caps_at_six_hours(self) -> None:
        self.assertEqual(rs.circuit_backoff_seconds(2), 0)
        self.assertEqual(rs.circuit_backoff_seconds(3), 900)
        self.assertEqual(rs.circuit_backoff_seconds(4), 1800)
        self.assertEqual(rs.circuit_backoff_seconds(5), 3600)
        self.assertEqual(rs.circuit_backoff_seconds(6), 7200)
        self.assertEqual(rs.circuit_backoff_seconds(7), 14400)
        self.assertEqual(rs.circuit_backoff_seconds(8), 21600)
        self.assertEqual(rs.circuit_backoff_seconds(20), 21600)

        state, _, last_fail = self._trip_breaker({"ok": False, "code": "revoked_key"})
        # After the first retry window expires, a further failure doubles backoff.
        state["lease_expires_at"] = rs.to_iso(last_fail + timedelta(seconds=60))
        state["shift_ends_at"] = rs.to_iso(last_fail + timedelta(days=1))
        next_probe_at = last_fail + timedelta(seconds=900 + 1)
        expected = [
            (4, 1800),
            (5, 3600),
            (6, 7200),
            (7, 14400),
            (8, 21600),
            (9, 21600),
        ]
        moment = next_probe_at
        for failures, backoff in expected:
            state, decision = rs.watchdog_decide(
                state,
                now=moment,
                instabox_probe=lambda: {"ok": False, "code": "revoked_key"},
            )
            self.assertEqual(state["instabox_consecutive_failures"], failures)
            self.assertEqual(state["instabox_circuit_backoff_seconds"], backoff)
            self.assertEqual(
                state["instabox_retry_after"],
                rs.to_iso(moment + timedelta(seconds=backoff)),
            )
            self.assertTrue(state["instabox_circuit_open"])
            moment = moment + timedelta(seconds=backoff + 1)
            state["lease_expires_at"] = rs.to_iso(moment)
            state["shift_ends_at"] = rs.to_iso(moment + timedelta(days=1))

    def test_open_circuit_skips_probe_and_stays_on_github_actions(self) -> None:
        state, _, last_fail = self._trip_breaker({"ok": False, "code": "revoked_key"})
        # Lease expires before the circuit retry window so watchdog can act.
        state["lease_expires_at"] = rs.to_iso(last_fail + timedelta(seconds=60))
        check_at = last_fail + timedelta(seconds=120)
        called = []

        def probe():
            called.append(True)
            return {"ok": True}

        new_state, decision = rs.watchdog_decide(
            state, now=check_at, instabox_probe=probe
        )
        self.assertEqual(called, [])
        self.assertEqual(decision["action"], "dispatch_github")
        self.assertEqual(decision["reason"], "instabox_circuit_open")
        self.assertTrue(decision["probe_skipped"])
        self.assertEqual(new_state["active_runner"], "github_actions")
        self.assertEqual(new_state["history"][-1]["reason"], "instabox_circuit_open")

        # InstaBox cannot acquire the baton while the circuit is open.
        blocked = rs.try_acquire(new_state, "instabox", now=check_at, lease_seconds=900)
        self.assertFalse(blocked["acquired"])
        self.assertEqual(blocked["reason"], "instabox_circuit_open")
        self.assertEqual(blocked["fallback"], "github_actions")
        self.assertEqual(blocked["retry_after"], state["instabox_retry_after"])

    def test_successful_probe_resets_circuit_breaker(self) -> None:
        state, _, last_fail = self._trip_breaker({"ok": False, "code": "suspended"})
        after_retry = last_fail + timedelta(seconds=900 + 1)
        state["lease_expires_at"] = rs.to_iso(last_fail + timedelta(seconds=60))
        new_state, decision = rs.watchdog_decide(
            state, now=after_retry, instabox_probe=lambda: {"ok": True}
        )
        self.assertEqual(decision["action"], "run_instabox")
        self.assertEqual(new_state["active_runner"], "instabox")
        self.assertFalse(new_state["instabox_circuit_open"])
        self.assertEqual(new_state["instabox_consecutive_failures"], 0)
        self.assertIsNone(new_state["instabox_retry_after"])
        self.assertIsNone(new_state["instabox_last_failure_code"])
        self.assertEqual(new_state["instabox_circuit_backoff_seconds"], 0)
        self.assertFalse(decision["instabox_circuit_open"])

    def test_probe_instabox_classifies_revoked_key_without_leaking_key(self) -> None:
        out = json.dumps(
            {
                "error": {
                    "code": "revoked_key",
                    "message": f"key revoked for {FAKE_API_KEY}",
                }
            }
        )

        def runner(argv, **kwargs):
            return FakeCompleted(1, out, "")

        import os

        with mock.patch.dict(
            os.environ,
            {"INSTABOX_API_KEY": FAKE_API_KEY, "PATH": os.environ.get("PATH", "")},
            clear=False,
        ):
            probe = relay_watchdog.probe_instabox("demo-box", runner=runner)
        self.assertFalse(probe["ok"])
        self.assertEqual(probe["code"], "revoked_key")
        self.assertNotIn(FAKE_API_KEY, json.dumps(probe))
        self.assertEqual(rs.classify_instabox_failure(probe), "revoked_key")

    def test_state_contains_circuit_breaker_and_recovery_fields(self) -> None:
        state = rs.default_state(T0)
        for key in (
            "instabox_consecutive_failures",
            "instabox_circuit_open",
            "instabox_retry_after",
            "instabox_circuit_backoff_seconds",
            "instabox_last_failure_code",
            "last_recovery_gap_recorded_for",
        ):
            self.assertIn(key, state)


class TestRecoveryGap(unittest.TestCase):
    def test_long_gap_logs_event_and_resumes_without_replay(self) -> None:
        now_real = rs.utc_now()
        old = now_real - timedelta(hours=1)
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            state = rs.default_state(old)
            state["cycle_count"] = 5
            state["last_checkpoint_at"] = rs.to_iso(old)
            state["checkpoints"] = [
                {
                    "at": rs.to_iso(old),
                    "runner": "github_actions",
                    "cycle_count": 5,
                    "telemetry_line_count": 10,
                    "fence_line_count": 0,
                    "commit": "abc123",
                }
            ]
            rs.save_state(state, state_path, now=old)

            seen = []

            def fake_cycle(*, repo_root, cycle, dry_run, timeout_seconds):
                seen.append(cycle)
                with open(Path(repo_root) / "cycle_telemetry.jsonl", "a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"record_type": "engineer_cycle", "cycle_id": cycle}) + "\n")
                return {"ok": True, "returncode": 0, "stdout": "", "stderr": ""}

            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=60,
                shift_seconds=rs.GITHUB_SHIFT_SECONDS,
                lease_seconds=900,
                checkpoint_every=1,
                max_cycles=1,
                dry_run=True,
                cycle_runner=fake_cycle,
            )
            self.assertTrue(summary["ran"])
            self.assertGreaterEqual(summary["recovery_gap_seconds"], 3500)
            self.assertEqual(seen, [6])  # resumes at last verified checkpoint + 1

            lines = [
                json.loads(line)
                for line in (repo / "cycle_telemetry.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            gap_events = [item for item in lines if item.get("record_type") == "recovery_gap"]
            self.assertEqual(len(gap_events), 1)
            event = gap_events[0]
            self.assertGreaterEqual(event["recovery_gap_seconds"], 3500)
            self.assertEqual(event["cycle_count"], 5)
            self.assertEqual(event["resume_cycle_count"], 5)
            self.assertEqual(event["last_verified_checkpoint"]["cycle_count"], 5)
            self.assertEqual(event["runner"], "github_actions")

            saved = rs.load_state(state_path)
            self.assertEqual(
                saved["last_recovery_gap_recorded_for"], rs.to_iso(old)
            )
            self.assertEqual(saved["cycle_count"], 6)

    def test_short_gap_does_not_log_event(self) -> None:
        now_real = rs.utc_now()
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            state_path = repo / "state" / "relay_state.json"
            state = rs.default_state(now_real)
            state["last_checkpoint_at"] = rs.to_iso(now_real)
            rs.save_state(state, state_path, now=now_real)

            def fake_cycle(**kwargs):
                return {"ok": True, "returncode": 0}

            summary = relay_loop.run_shift(
                runner="github_actions",
                repo_root=repo,
                state_path=state_path,
                max_seconds=60,
                max_cycles=1,
                dry_run=True,
                cycle_runner=fake_cycle,
            )
            self.assertTrue(summary["ran"])
            self.assertEqual(summary["recovery_gap_seconds"], 0)
            text = (repo / "cycle_telemetry.jsonl").read_text(encoding="utf-8") if (repo / "cycle_telemetry.jsonl").exists() else ""
            self.assertNotIn("recovery_gap", text)


class TestAtomicSnapshotWrites(unittest.TestCase):
    def test_atomic_write_json_replaces_and_leaves_no_temp(self) -> None:
        from atomic_state import atomic_write_json

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = root / ".sask_demo.json"
            atomic_write_json(path, {"value": 1}, indent=2)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": 1})
            atomic_write_json(path, {"value": 2}, indent=2)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"value": 2})
            leftovers = [item.name for item in root.iterdir() if item.name != ".sask_demo.json"]
            self.assertEqual(leftovers, [])

    def test_sask_snapshot_writers_produce_valid_json_without_temp_files(self) -> None:
        import telos
        from telos_v2 import EpistemicCuriosityEngine
        from verify import EgoRatchet

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger_path = root / ".sask_goal_ledger.json"
            ledger = telos.GoalStreamLedger(ledger_path)
            self.assertTrue(ledger.register("k1", {"goal_id": "g1", "status": "QUEUED"}))
            ledger.save()
            ledger_payload = json.loads(ledger_path.read_text(encoding="utf-8"))
            self.assertEqual(ledger_payload["count"], 1)
            self.assertIn("k1", ledger_payload["records"])

            curiosity_path = root / ".sask_curiosity.json"
            engine = EpistemicCuriosityEngine(state_path=curiosity_path)
            saved = engine.save()
            self.assertEqual(saved, curiosity_path)
            self.assertIsInstance(json.loads(curiosity_path.read_text(encoding="utf-8")), dict)

            ratchet_path = root / ".sask_ego_ratchet.json"
            ratchet = EgoRatchet(state_path=ratchet_path)
            ratchet.record(4, 5)
            ratchet_payload = json.loads(ratchet_path.read_text(encoding="utf-8"))
            self.assertEqual(ratchet_payload["high_watermark_passed"], 4)

            names = {item.name for item in root.iterdir()}
            self.assertEqual(
                names,
                {".sask_goal_ledger.json", ".sask_curiosity.json", ".sask_ego_ratchet.json"},
            )

    def test_telos_snapshot_writers_use_atomic_state_helper(self) -> None:
        for filename in (
            "telos.py",
            "telos_v2.py",
            "egraph_engine.py",
            "meta_prover.py",
            "manifold_bridge.py",
            "devil_advocate.py",
            "verify.py",
        ):
            source = (ROOT / filename).read_text(encoding="utf-8")
            self.assertIn("atomic_write_json", source, filename)


class TestHoldoutReadOnlyGuard(unittest.TestCase):
    def test_mutate_blocks_holdout_write(self) -> None:
        import mutate

        with tempfile.TemporaryDirectory() as raw:
            holdout = Path(raw) / "verify_holdout_suite.json"
            original = '{"suite": "holdout", "cases": []}'
            holdout.write_text(original, encoding="utf-8")
            with self.assertRaises(PermissionError):
                mutate.SurgicalAstModifier.mutate_file(holdout, lambda tree: None)
            self.assertEqual(holdout.read_text(encoding="utf-8"), original)

    def test_novelty_vault_blocks_holdout_writes(self) -> None:
        import novelty_vault

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            holdout = root / "verify_holdout_suite.json"
            original = '{"suite": "holdout", "cases": []}'
            holdout.write_text(original, encoding="utf-8")
            with self.assertRaises(PermissionError):
                novelty_vault._write_private(holdout, "changed")
            with self.assertRaises(PermissionError):
                novelty_vault._write_bytes_private(holdout, b"changed")
            with self.assertRaises(PermissionError):
                novelty_vault._append_line(holdout, {"x": 1})
            self.assertEqual(holdout.read_text(encoding="utf-8"), original)

            result = novelty_vault.observe_verified(
                artifact="def solve(x): return x + 1\n",
                label="holdout-guard-smoke",
                root=root,
                formal=True,
                verification={"passed": True, "reason_code": "ok"},
            )
            self.assertEqual(result["status"], "quarantined")
            self.assertEqual(holdout.read_text(encoding="utf-8"), original)


class TestTelosConsistency(unittest.TestCase):
    def test_repository_snapshots_are_consistent(self) -> None:
        import telos

        report = telos.check_telos_consistency(ROOT)
        self.assertTrue(report["ok"], report["issues"])
        self.assertGreater(report["manifest_goals"], 0)
        self.assertGreater(report["ledger_records"], 0)
        self.assertGreater(report["stream_objectives"], 0)
        self.assertEqual(report["stream_produced"], report["ledger_records"])

    def test_missing_snapshots_are_reported_without_raising(self) -> None:
        import telos

        with tempfile.TemporaryDirectory() as raw:
            report = telos.check_telos_consistency(raw)
            self.assertFalse(report["ok"])
            self.assertTrue(any("missing goals_manifest.json" in issue for issue in report["issues"]))


class TestTelemetryHooks(unittest.TestCase):
    def test_cycle_record_appends_progress_and_circuit_fields(self) -> None:
        import cycle_telemetry as ct
        from core import health_metrics as hm

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger = root / "cycle_telemetry.jsonl"
            latest = root / "cycle_telemetry.json"
            state_path = root / "relay_state.json"
            now = datetime.now(timezone.utc).isoformat()
            ledger.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "record_type": "verification_verdict",
                                "ts": now,
                                "passed": True,
                                "artifact_id": "art-1",
                                "version": 1,
                            }
                        ),
                        json.dumps(
                            {
                                "record_type": "verification_verdict",
                                "ts": now,
                                "passed": False,
                                "reason": "verify timeout in sandbox",
                            }
                        ),
                        json.dumps(
                            {
                                "record_type": "verification_verdict",
                                "ts": now,
                                "passed": False,
                                "reason": "verify timeout in sandbox",
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "instabox_circuit_open": True,
                        "instabox_consecutive_failures": 3,
                        "instabox_retry_after": "2026-12-27T09:00:00Z",
                        "instabox_last_failure_code": "revoked_key",
                        "instabox_circuit_backoff_seconds": 900,
                    }
                ),
                encoding="utf-8",
            )
            original = (ct.LEDGER_PATH, ct.LATEST_PATH, ct.RELAY_STATE_PATH)
            ct.LEDGER_PATH = ledger
            ct.LATEST_PATH = latest
            ct.RELAY_STATE_PATH = state_path
            try:
                record = ct.CycleRecorder(7, source="test").finish(
                    True,
                    "ok",
                    details={"test_report": {"passed": 3, "failed": 1, "total": 4}},
                )
            finally:
                ct.LEDGER_PATH, ct.LATEST_PATH, ct.RELAY_STATE_PATH = original

            self.assertIsNotNone(record)
            # Existing fields stay intact.
            for key in ("cycle_id", "duration_seconds", "steps", "outcomes", "tuning"):
                self.assertIn(key, record)
            # New hooks are appended alongside them.
            self.assertEqual(record["non_trivial_passed_24h"], 1)
            self.assertEqual(
                record["repeat_failure_signature"],
                hm.failure_signature("verify timeout in sandbox"),
            )
            self.assertEqual(record["toy_pass_rate"], 0.0)
            self.assertTrue(record["instabox_circuit"]["open"])
            self.assertEqual(record["instabox_circuit"]["consecutive_failures"], 3)
            self.assertEqual(record["instabox_circuit"]["last_failure_code"], "revoked_key")
            last_line = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(last_line["cycle_id"], 7)
            self.assertTrue(last_line["instabox_circuit"]["open"])


if __name__ == "__main__":
    unittest.main()
