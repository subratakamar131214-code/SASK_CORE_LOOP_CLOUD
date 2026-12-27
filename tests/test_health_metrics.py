"""Tests for real-progress health metrics computed from cycle_telemetry.jsonl."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import health_metrics as hm

NOW = datetime(2026, 12, 27, 12, 0, 0, tzinfo=timezone.utc)


def _write_jsonl(path: Path, records) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            if isinstance(record, str):
                handle.write(record + "\n")
            else:
                handle.write(json.dumps(record) + "\n")


class TestHealthMetrics(unittest.TestCase):
    def test_computes_real_progress_metrics_from_ledger(self) -> None:
        recent = (NOW - timedelta(hours=2)).isoformat()
        old = (NOW - timedelta(hours=25)).isoformat()
        records = [
            "{not valid json",
            # Accepted non-trivial verification passes in the 24h window.
            {
                "record_type": "verification_verdict",
                "ts": recent,
                "passed": True,
                "artifact_id": "art-1",
                "version": 2,
                "label": "calculator",
            },
            # Same artifact/version counted once.
            {
                "record_type": "verification_verdict",
                "ts": recent,
                "passed": True,
                "artifact_id": "art-1",
                "version": 2,
                "label": "calculator",
            },
            # Failed verification is not accepted.
            {
                "record_type": "verification_verdict",
                "ts": recent,
                "passed": False,
                "artifact_id": "art-fail",
                "version": 1,
            },
            # Toy proofs and dry-run records are excluded from accepted count.
            {
                "record_type": "verification_verdict",
                "ts": recent,
                "passed": True,
                "stage": "impossible_toy",
                "artifact_id": "toy-1",
            },
            {
                "record_type": "artifact_synthesis",
                "ts": recent,
                "action": "created",
                "status": "success",
                "dry_run": True,
                "toy_ok": True,
                "artifact_id": "art-dry",
            },
            # Accepted non-trivial artifact created outside dry-run after toy gate.
            {
                "record_type": "artifact_synthesis",
                "ts": recent,
                "action": "created",
                "status": "success",
                "dry_run": False,
                "toy_ok": True,
                "artifact_id": "art-2",
                "version": 1,
            },
            # Outside the 24h window.
            {
                "record_type": "verification_verdict",
                "ts": old,
                "passed": True,
                "artifact_id": "art-old",
                "version": 1,
            },
            # Toy proof counts from build_protocol (preferred over metrics copy).
            {
                "record_type": "engineer_cycle",
                "ts": recent,
                "build_protocol": {
                    "impossible_toy": {"attempted": 4, "passed": 3, "failed": 1}
                },
                "metrics": {
                    "protocol_toy_attempted": 4,
                    "protocol_toy_passed": 3,
                    "protocol_toy_failed": 1,
                    "engineer_attempted": 2,
                    "engineer_succeeded": 2,
                },
            },
            # Toy proof counts from metrics fallback when build_protocol is absent.
            {
                "record_type": "engineer_cycle",
                "ts": recent,
                "metrics": {
                    "protocol_toy_attempted": 2,
                    "protocol_toy_passed": 1,
                    "protocol_toy_failed": 1,
                    "engineer_attempted": 1,
                    "engineer_succeeded": 1,
                },
            },
            # Repeated failure reasons.
            {
                "record_type": "relay_event",
                "ts": recent,
                "status": "fail",
                "reason": "verify timeout in sandbox",
            },
            {
                "record_type": "relay_event",
                "ts": recent,
                "status": "fail",
                "reason": "verify   timeout in sandbox",
            },
            {
                "record_type": "relay_event",
                "ts": recent,
                "status": "fail",
                "reason": "different transient failure",
            },
        ]
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cycle_telemetry.jsonl"
            _write_jsonl(path, records)
            result = hm.compute_health_metrics(path, now=NOW)

        self.assertEqual(result["artifacts_accepted_24h"], 2)
        self.assertEqual(result["toy_proofs_passed"], 4)
        self.assertEqual(result["toy_proofs_failed"], 2)
        self.assertEqual(result["toy_proofs_attempted"], 6)
        self.assertAlmostEqual(result["toy_pass_rate"], 4 / 6, places=5)
        expected_sig = hm.failure_signature("verify timeout in sandbox")
        self.assertEqual(result["repeat_failure_signature"], expected_sig)
        self.assertEqual(result["repeat_failure_count"], 2)
        self.assertEqual(result["repeat_failure_reason"], "verify timeout in sandbox")

    def test_missing_or_empty_ledger_returns_zero_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "missing.jsonl"
            result = hm.compute_health_metrics(path, now=NOW)
            self.assertEqual(result["artifacts_accepted_24h"], 0)
            self.assertEqual(result["toy_pass_rate"], 0.0)
            self.assertIsNone(result["repeat_failure_signature"])
            empty = Path(raw) / "empty.jsonl"
            empty.write_text("", encoding="utf-8")
            compact = hm.compact_metrics(empty, now=NOW)
            self.assertEqual(
                set(compact),
                {"artifacts_accepted_24h", "toy_pass_rate", "repeat_failure_signature"},
            )

    def test_failure_signature_is_stable_and_short(self) -> None:
        first = hm.failure_signature("Verify timeout in sandbox 12")
        second = hm.failure_signature("verify   timeout in sandbox 47")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 12)
        self.assertNotEqual(first, hm.failure_signature("other error"))

    def test_energy_conservation_wall_is_not_repeat_failure(self) -> None:
        # Regression for 790c5162a753: energy_conservation is an expected wall
        # on successful engineer cycles, not a repeat failure.
        self.assertEqual(hm.failure_signature("energy_conservation"), "790c5162a753")
        self.assertIn("energy_conservation", hm.INFORMATIONAL_WALLS)
        records = [
            {
                "record_type": "engineer_cycle",
                "ts": NOW.isoformat(),
                "metrics": {"engineer_attempted": 15, "engineer_succeeded": 15},
                "wall_hit_reasons": ["energy_conservation"],
            },
            {
                "record_type": "engineer_cycle",
                "ts": NOW.isoformat(),
                "metrics": {"engineer_attempted": 15, "engineer_succeeded": 15},
                "wall_hit_reasons": ["energy_conservation"],
            },
        ]
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cycle_telemetry.jsonl"
            _write_jsonl(path, records)
            result = hm.compute_health_metrics(path, now=NOW)
        self.assertIsNone(result["repeat_failure_signature"])
        self.assertIsNone(result["repeat_failure_reason"])
        self.assertEqual(result["repeat_failure_count"], 0)

    def test_failed_engineer_cycle_wall_still_counts(self) -> None:
        records = [
            {
                "record_type": "engineer_cycle",
                "ts": NOW.isoformat(),
                "metrics": {"engineer_attempted": 3, "engineer_succeeded": 1},
                "wall_hit_reasons": ["verify timeout"],
            }
        ]
        with tempfile.TemporaryDirectory() as raw:
            path = Path(raw) / "cycle_telemetry.jsonl"
            _write_jsonl(path, records)
            result = hm.compute_health_metrics(path, now=NOW)
        self.assertEqual(
            result["repeat_failure_signature"],
            hm.failure_signature("verify timeout"),
        )


class TestEngineerHealthFields(unittest.TestCase):
    def test_engineer_cycle_record_contains_health_fields(self) -> None:
        from engineer import EngineeringEngine

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=True)
            result = engine.run()
            self.assertTrue(result["ok"])
            lines = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8").strip().splitlines()
            record = json.loads(lines[-1])
            self.assertIn("cycle_count", record)
            self.assertEqual(record["cycle_count"], 1)
            self.assertIn("artifacts_accepted_24h", record)
            self.assertIn("toy_pass_rate", record)
            self.assertIn("repeat_failure_signature", record)
            self.assertIn("artifacts_accepted_24h", record["metrics"])
            self.assertIn("toy_pass_rate", record["metrics"])
            self.assertIn("repeat_failure_signature", record["metrics"])
            self.assertIn("non_trivial_passed_24h", record)
            self.assertIn("instabox_circuit", record)
            self.assertIn("non_trivial_passed_24h", record["metrics"])
            self.assertIn("instabox_circuit", record["metrics"])
            self.assertFalse(record["instabox_circuit"]["open"])
            self.assertEqual(record["instabox_circuit"]["consecutive_failures"], 0)


if __name__ == "__main__":
    unittest.main()
