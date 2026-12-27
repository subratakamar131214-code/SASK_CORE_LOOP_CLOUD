"""Tests for streaming harvest, dedupe, rotation, and holdout isolation."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import data_harvester as dh


class TestDataHarvester(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_ledger(self, rows):
        path = self.root / "cycle_telemetry.jsonl"
        path.write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
        return path

    def test_stream_dedupes_and_keeps_required_metadata(self) -> None:
        record = {
            "record_type": "engineer_cycle",
            "ts": "2026-12-27T00:00:00+00:00",
            "cycle_id": 7,
            "metrics": {"engineer_succeeded": 1},
            "success": True,
        }
        verdict = {
            "record_type": "verification_verdict",
            "passed": False,
            "counterexample": {"x": 1},
            "reason": "mismatch",
        }
        self._write_ledger([record, record, verdict])
        harvester = dh.Harvester(self.root, shard_max_lines=1)
        summary = harvester.harvest()
        self.assertEqual(summary["new_records"], 2)
        self.assertEqual(summary["duplicates"], 1)
        self.assertEqual(summary["shards_written"], 2)
        shards = sorted((self.root / "data" / "harvested").glob("shard-*.jsonl"))
        self.assertEqual(len(shards), 2)
        rows = []
        for shard in shards:
            for line in shard.read_text(encoding="utf-8").splitlines():
                rows.append(json.loads(line))
        for row in rows:
            for field in dh.REQUIRED_FIELDS:
                self.assertIn(field, row)
            self.assertIn(row["outcome"], ("proved", "disproved_with_counterexample"))
        outcomes = {row["outcome"] for row in rows}
        self.assertEqual(outcomes, {"proved", "disproved_with_counterexample"})
        index = json.loads(
            (self.root / "data" / "harvested" / "index.json").read_text("utf-8")
        )
        self.assertEqual(index["totals"]["harvested_records"], 2)

    def test_holdout_suite_and_records_are_isolated(self) -> None:
        holdout = self.root / "verify_holdout_suite.json"
        original = '{"secret": "holdout cases"}'
        holdout.write_text(original, encoding="utf-8")
        rows = [
            {"record_type": "cycle", "success": True, "prompt": "ok"},
            {"record_type": "cycle", "source": "verify_holdout_suite", "prompt": "leak"},
            {"record_type": "cycle", "source": "telemetry", "note": "verify_holdout_suite.json"},
        ]
        self._write_ledger(rows)
        harvester = dh.Harvester(self.root)
        summary = harvester.harvest(stream_paths=[holdout, self.root / "cycle_telemetry.jsonl"])
        self.assertGreaterEqual(summary["skipped_holdout"], 3)
        self.assertEqual(summary["new_records"], 1)
        self.assertEqual(holdout.read_text(encoding="utf-8"), original)
        shard = next((self.root / "data" / "harvested").glob("shard-*.jsonl"))
        self.assertNotIn("holdout", shard.read_text(encoding="utf-8").lower())

    def test_index_hash_dedupe_across_runs(self) -> None:
        self._write_ledger([{"record_type": "cycle", "success": True}])
        first = dh.Harvester(self.root).harvest()
        second = dh.Harvester(self.root).harvest()
        self.assertEqual(first["new_records"], 1)
        self.assertEqual(second["new_records"], 0)
        self.assertGreaterEqual(second["duplicates"], 1)


if __name__ == "__main__":
    unittest.main()
