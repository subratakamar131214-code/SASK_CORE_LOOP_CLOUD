"""Tests for extended telemetry hooks and scheduler/harvester/training state."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import telemetry_hooks


class TestTelemetryHooks(unittest.TestCase):
    def test_all_extended_keys_present_with_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = telemetry_hooks.collect_extended_telemetry(tmp, rss_mb_peak=12.5)
            for key in telemetry_hooks.EXTENDED_KEYS:
                self.assertIn(key, data)
            self.assertEqual(data["rss_mb_peak"], 12.5)
            self.assertEqual(data["harvested_records"], 0)
            self.assertEqual(data["adapter_type_queued"], "none")
            self.assertTrue(data["tools_used"])
            self.assertIn("stdlib_exact", data["tools_used"])

    def test_reads_existing_state_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "state").mkdir()
            (root / "data" / "harvested").mkdir(parents=True)
            (root / "state" / "solver_gaps.json").write_text(
                json.dumps({"gaps": [{"key": "a"}, {"key": "b"}]}), encoding="utf-8"
            )
            (root / "state" / "lookahead_branches.json").write_text(
                json.dumps(
                    {
                        "totals": {
                            "branches_pruned": 4,
                            "branches_rescued_lookahead": 2,
                            "counterexamples_repaired": 1,
                        }
                    }
                ),
                encoding="utf-8",
            )
            (root / "data" / "harvested" / "index.json").write_text(
                json.dumps(
                    {
                        "totals": {
                            "harvested_records": 9,
                            "unknown_undecidable_count": 3,
                            "units_valid": 2,
                            "axiom_violations": 1,
                        }
                    }
                ),
                encoding="utf-8",
            )
            (root / "state" / "adapter_trigger_state.json").write_text(
                json.dumps(
                    {
                        "rlvr_samples_logged": 10,
                        "adapter_trigger_ready": True,
                        "adapter_type_queued": "lora",
                    }
                ),
                encoding="utf-8",
            )
            data = telemetry_hooks.collect_extended_telemetry(root)
            self.assertEqual(data["solver_gaps_detected"], 2)
            self.assertEqual(data["branches_pruned"], 4)
            self.assertEqual(data["branches_rescued_lookahead"], 2)
            self.assertEqual(data["counterexamples_repaired"], 1)
            self.assertEqual(data["harvested_records"], 9)
            self.assertEqual(data["unknown_undecidable_count"], 3)
            self.assertEqual(data["units_valid"], 2)
            self.assertEqual(data["axiom_violations"], 1)
            self.assertEqual(data["rlvr_samples_logged"], 10)
            self.assertTrue(data["adapter_trigger_ready"])
            self.assertEqual(data["adapter_type_queued"], "lora")


if __name__ == "__main__":
    unittest.main()
