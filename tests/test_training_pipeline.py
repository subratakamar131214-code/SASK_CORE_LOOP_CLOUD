"""Tests for SFT/preference/RLVR datasets, holdout exclusion, and adapters."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import training_pipeline as tp


class TestTrainingPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        harvest = self.root / "data" / "harvested"
        harvest.mkdir(parents=True)
        records = [
            {"id": "p1", "domain": "logic", "variant": "smt_lia", "outcome": "proved",
             "maturity_tier": "stable", "language_or_solver": "z3", "logic_system": "SMT",
             "axioms": ["classical_logic"], "trusted_base": "z3"},
            {"id": "p1", "domain": "logic", "variant": "smt_lia", "outcome": "timeout",
             "maturity_tier": "stable", "language_or_solver": "z3", "logic_system": "SMT",
             "axioms": ["classical_logic"], "trusted_base": "z3"},
            {"id": "p2", "domain": "logic", "variant": "smt_lia", "outcome": "proved",
             "maturity_tier": "research_preview", "language_or_solver": "rattle",
             "logic_system": "AnTT", "axioms": ["a"], "trusted_base": "rattle"},
            {"id": "p3", "domain": "logic", "variant": "smt_lia", "outcome": "proved",
             "source": "holdout", "maturity_tier": "stable"},
        ]
        (harvest / "shard-00001.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )
        (self.root / "verify_holdout_suite.json").write_text('{"frozen": true}', encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rlvr_rewards_and_penalties(self) -> None:
        proved = tp.rlvr_reward({"outcome": "proved", "maturity_tier": "stable"})
        self.assertEqual(proved["verifiable_reward"], 1.0)
        self.assertEqual(proved["penalties"], [])
        risky = tp.rlvr_reward({"outcome": "proved", "maturity_tier": "research_preview"})
        self.assertEqual(risky["verifiable_reward"], 0.0)
        self.assertIn("tcb_risk_penalty", risky["penalties"])
        timed = tp.rlvr_reward({"outcome": "timeout", "maturity_tier": "stable"})
        self.assertEqual(timed["verifiable_reward"], -0.5)
        self.assertIn("timeout_penalty", timed["penalties"])
        unknown = tp.rlvr_reward({"outcome": "unknown_undecidable", "maturity_tier": "experimental_pre_alpha"})
        self.assertEqual(unknown["verifiable_reward"], -1.5)

    def test_build_samples_excludes_holdout(self) -> None:
        pipeline = tp.TrainingPipeline(self.root)
        sft = pipeline.build_samples("sft")
        self.assertEqual(len(sft), 2)  # held-out p3 excluded; timeout excluded from sft
        for sample in sft:
            self.assertNotEqual(sample.get("prompt"), "p3")
        preference = pipeline.build_samples("preference")
        self.assertEqual(len(preference), 1)
        self.assertEqual(preference[0]["chosen"]["outcome"], "proved")
        rlvr = pipeline.build_samples("rlvr")
        self.assertEqual(len(rlvr), 3)

    def test_logging_and_adapter_trigger_tracking(self) -> None:
        config_dir = self.root / "config"
        config_dir.mkdir()
        variants = json.loads(json.dumps(tp.DEFAULT_VARIANTS_CONFIG))
        variants["adapter_trigger"]["threshold_samples"] = 2
        (config_dir / "training_variants.json").write_text(
            json.dumps(variants), encoding="utf-8"
        )
        pipeline = tp.TrainingPipeline(self.root)
        state = pipeline.run(preferred_adapter="dora")
        self.assertEqual(state["rlvr_samples"], 3)
        self.assertTrue(state["adapter_trigger_ready"])
        self.assertEqual(state["adapter_type_queued"], "dora")
        saved = json.loads(
            (self.root / "state" / "adapter_trigger_state.json").read_text("utf-8")
        )
        self.assertTrue(saved["adapter_trigger_ready"])
        self.assertEqual(saved["adapter_type_queued"], "dora")
        # Re-running does not inflate deduplicated counts.
        state_again = pipeline.run(preferred_adapter="dora")
        self.assertEqual(state_again["rlvr_samples_logged"], 3)

    def test_queue_adapter_requires_ready_trigger(self) -> None:
        pipeline = tp.TrainingPipeline(self.root)
        state = pipeline.queue_adapter("lora")
        self.assertFalse(state["adapter_trigger_ready"])
        self.assertEqual(state["adapter_type_queued"], "none")

    def test_unknown_only_rows_do_not_trigger_adapter(self) -> None:
        # Count threshold met, but no proved/disproved or SFT/preference signal.
        config_dir = self.root / "config"
        config_dir.mkdir(exist_ok=True)
        variants = json.loads(json.dumps(tp.DEFAULT_VARIANTS_CONFIG))
        variants["adapter_trigger"]["threshold_samples"] = 2
        variants["adapter_trigger"]["min_signal_samples"] = 1
        (config_dir / "training_variants.json").write_text(
            json.dumps(variants), encoding="utf-8"
        )
        harvest = self.root / "data" / "harvested"
        for existing in harvest.glob("shard-*.jsonl"):
            existing.unlink()
        rows = [
            {"id": f"u{i}", "domain": "logic", "variant": "smt_lia",
             "outcome": "unknown_undecidable", "maturity_tier": "stable"}
            for i in range(4)
        ]
        (harvest / "shard-00002.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
        )
        pipeline = tp.TrainingPipeline(self.root)
        state = pipeline.run(preferred_adapter="lora")
        self.assertEqual(state["rlvr_samples"], 4)
        self.assertGreaterEqual(state["rlvr_samples_logged"], 2)
        self.assertEqual(state["signal_samples"], 0)
        self.assertFalse(state["signal_floor_met"])
        self.assertFalse(state["adapter_trigger_ready"])
        self.assertEqual(state["adapter_type_queued"], "none")
        self.assertEqual(state["trigger_block_reason"], "no_signal_quality_floor")

    def test_export_rlvr_excludes_holdout_and_refuses_holdout_target(self) -> None:
        summary = tp.export_rlvr(self.root, out_path=self.root / "data" / "training" / "out.jsonl")
        self.assertEqual(summary["exported"], 3)
        self.assertGreaterEqual(summary["excluded_holdout"], 1)
        self.assertEqual(summary["pre_dedup_count"], 3)
        self.assertEqual(summary["post_dedup_count"], 3)
        self.assertEqual(summary["duplicates_skipped"], 0)
        self.assertEqual(summary["outcome_distribution"].get("proved"), 2)
        self.assertEqual(summary["outcome_distribution"].get("timeout"), 1)
        content = (self.root / "data" / "training" / "out.jsonl").read_text("utf-8")
        self.assertNotIn("holdout", content.lower())
        with self.assertRaises(PermissionError):
            tp.export_rlvr(self.root, out_path=self.root / "verify_holdout_suite.json")


if __name__ == "__main__":
    unittest.main()
