"""Tests for sustained signal, adapter rollback, headroom, and translation parity."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import data_harvester as dh
import ops_headroom
import solver_factory
import training_pipeline as tp
import translation_parity


def _write_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


class TestSignalMonitorAndSeeding(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_signal_monitor_warns_on_unknown_starvation(self) -> None:
        starved = dh.signal_monitor(["unknown_undecidable"] * 20, window=20, unknown_ceiling=0.85)
        self.assertTrue(starved["signal_starvation_warning"])
        self.assertGreater(len(starved["priority_task_families"]), 0)
        self.assertEqual(starved["signal_samples"], 0)
        healthy = dh.signal_monitor(
            ["proved", "disproved_with_counterexample"] * 10, window=20, unknown_ceiling=0.85
        )
        self.assertFalse(healthy["signal_starvation_warning"])
        self.assertEqual(healthy["signal_samples"], 20)
        self.assertEqual(healthy["priority_task_families"], [])

    def test_harvest_records_signal_monitor_in_index(self) -> None:
        _write_jsonl(
            self.root / "cycle_telemetry.jsonl",
            [
                {"record_type": "cycle", "success": True, "prompt": "a"},
                {"record_type": "cycle", "success": True, "prompt": "b"},
            ],
        )
        summary = dh.Harvester(self.root, signal_window=10).harvest()
        self.assertFalse(summary["signal_starvation_warning"])
        index = json.loads((self.root / "data" / "harvested" / "index.json").read_text("utf-8"))
        self.assertEqual(index["signal_monitor"]["signal_samples"], 2)
        _write_jsonl(
            self.root / "data" / "traces" / "unknown.jsonl",
            [
                {
                    "record_type": "cycle",
                    "prompt": f"u{i}",
                    "outcome": "unknown_undecidable",
                }
                for i in range(12)
            ],
        )
        summary2 = dh.Harvester(self.root, signal_window=10, unknown_ceiling=0.8).harvest()
        self.assertTrue(summary2["signal_starvation_warning"])
        self.assertGreater(len(summary2["priority_task_families"]), 0)

    def test_verified_preference_pair_fallback_across_same_group(self) -> None:
        _write_jsonl(
            self.root / "data" / "harvested" / "shard-00001.jsonl",
            [
                {
                    "id": "ok1",
                    "domain": "algebra",
                    "variant": "exact_symbolic",
                    "outcome": "proved",
                    "maturity_tier": "stable",
                },
                {
                    "id": "bad1",
                    "domain": "algebra",
                    "variant": "exact_symbolic",
                    "outcome": "disproved_with_counterexample",
                    "maturity_tier": "stable",
                },
            ],
        )
        pipeline = tp.TrainingPipeline(self.root)
        seeded = pipeline.seed_sft_preference(max_sft=5, max_preference=5)
        self.assertEqual(seeded["preference_pairs"], 1)
        row = json.loads(
            (self.root / "data" / "training" / "preference_pairs.jsonl").read_text("utf-8").splitlines()[0]
        )
        self.assertEqual(row["chosen"]["outcome"], "proved")
        self.assertEqual(row["rejected"]["outcome"], "disproved_with_counterexample")

    def test_positive_signal_meets_gate_and_seeds_sft_preference(self) -> None:
        _write_jsonl(
            self.root / "data" / "harvested" / "shard-00001.jsonl",
            [
                {
                    "id": "sign1",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "outcome": "proved",
                    "maturity_tier": "stable",
                },
                {
                    "id": "sign1",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "outcome": "disproved_with_counterexample",
                    "maturity_tier": "stable",
                },
                {
                    "id": "hold",
                    "source": "verify_holdout_suite",
                    "outcome": "proved",
                    "maturity_tier": "stable",
                },
            ],
        )
        config_dir = self.root / "config"
        config_dir.mkdir()
        variants = json.loads(json.dumps(tp.DEFAULT_VARIANTS_CONFIG))
        variants["adapter_trigger"]["threshold_samples"] = 2
        (config_dir / "training_variants.json").write_text(json.dumps(variants), encoding="utf-8")
        pipeline = tp.TrainingPipeline(self.root)
        seeded = pipeline.seed_sft_preference(max_sft=5, max_preference=5)
        self.assertTrue(seeded["holdout_excluded"])
        self.assertEqual(seeded["sft_samples"], 2)
        self.assertEqual(seeded["preference_pairs"], 1)
        sft_text = (self.root / "data" / "training" / "sft_samples.jsonl").read_text("utf-8")
        self.assertNotIn("holdout", sft_text.lower())
        state = pipeline.run(preferred_adapter="lora")
        self.assertGreater(state["signal_samples"], 0)
        self.assertTrue(state["signal_floor_met"])
        self.assertTrue(state["adapter_trigger_ready"])
        self.assertEqual(state["trigger_block_reason"], None)


class TestAdapterRegressionContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _write_jsonl(
            self.root / "data" / "harvested" / "shard-00001.jsonl",
            [
                {"id": "c1", "domain": "logic", "variant": "smt_lia", "outcome": "proved"},
                {"id": "c2", "domain": "logic", "variant": "smt_lia", "outcome": "disproved_with_counterexample"},
            ],
        )
        self.pipeline = tp.TrainingPipeline(self.root)
        self.pipeline.ensure_smoke_eval_set()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _metrics(self, **overrides):
        base = {
            "verified_pass_rate": 0.9,
            "abstention_rate": 0.1,
            "unit_validity": 0.95,
            "solver_contracts_ok": True,
        }
        base.update(overrides)
        return base

    def test_contract_fields_present_and_blocks_low_pass_rate(self) -> None:
        contract = self.pipeline.regression_contract()
        for field in (
            "min_verified_pass_rate",
            "max_regression_vs_base",
            "max_abstention_rate",
            "unit_validity_floor",
            "smoke_eval_set",
        ):
            self.assertIn(field, contract)
        result = self.pipeline.check_adapter_regression(self._metrics(verified_pass_rate=0.2))
        self.assertFalse(result["passed"])
        self.assertIn("verified_pass_rate_below_floor", result["violations"])
        broken = self.pipeline.check_adapter_regression(self._metrics(solver_contracts_ok=False))
        self.assertFalse(broken["passed"])
        self.assertIn("solver_call_contract_broken", broken["violations"])

    def test_atomic_promotion_and_auto_rollback_pointer(self) -> None:
        base = self._metrics()
        ok = self.pipeline.promote_adapter("lora", self._metrics(verified_pass_rate=0.88), base)
        self.assertTrue(ok["contract"]["passed"])
        self.assertEqual(ok["state"]["active_adapter"], "lora")
        self.assertEqual(ok["state"]["previous_known_good_adapter"], "base")

        bad = self.pipeline.promote_adapter("dora", self._metrics(verified_pass_rate=0.3), base)
        self.assertFalse(bad["contract"]["passed"])
        self.assertIn("regression_contract_failed", bad["state"]["rollback_reason"])
        # Current known-good adapter remains active after a failed candidate.
        self.assertEqual(bad["state"]["active_adapter"], "lora")
        saved = json.loads(
            (self.root / "state" / "adapter_trigger_state.json").read_text("utf-8")
        )
        self.assertEqual(saved["active_adapter"], "lora")
        self.assertTrue(str(saved["rollback_reason"]).startswith("regression_contract_failed"))

        rolled = self.pipeline.rollback_adapter("solver_contract_breach")
        self.assertEqual(rolled["state"]["active_adapter"], "base")
        self.assertEqual(rolled["state"]["rollback_reason"], "solver_contract_breach")
        saved2 = json.loads(
            (self.root / "state" / "adapter_trigger_state.json").read_text("utf-8")
        )
        self.assertEqual(saved2["previous_known_good_adapter"], "base")
        self.assertEqual(saved2["active_adapter"], "base")
        self.assertEqual(saved2["adapter_history"][-1]["event"], "rollback")


class TestOpsHeadroom(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_drift_statuses(self) -> None:
        manifest = {"python": "3.13.5", "packages": {"z3-solver": "5.5.0.0"}}
        with mock.patch.object(ops_headroom, "_installed_version", return_value="5.5.0.0"), mock.patch.object(
            ops_headroom, "_import_ok", return_value=True
        ):
            self.assertEqual(
                ops_headroom.check_solver_drift(self.root, manifest=manifest)["status"], "ok"
            )
        with mock.patch.object(ops_headroom, "_installed_version", return_value="4.12.0"), mock.patch.object(
            ops_headroom, "_import_ok", return_value=True
        ):
            result = ops_headroom.check_solver_drift(self.root, manifest=manifest)
            self.assertEqual(result["status"], "version_drift")
            self.assertFalse(result["ok"])
            self.assertEqual(result["drifted"], ["z3-solver"])
        with mock.patch.object(ops_headroom, "_installed_version", return_value=None), mock.patch.object(
            ops_headroom, "_import_ok", return_value=False
        ):
            result = ops_headroom.check_solver_drift(self.root, manifest=manifest)
            self.assertEqual(result["status"], "missing_package")
            self.assertEqual(result["missing"], ["z3-solver"])
        importlib_fail = mock.patch.object(ops_headroom, "_installed_version", return_value="5.5.0.0"), mock.patch.object(
            ops_headroom, "_import_ok", return_value=False
        )
        with importlib_fail[0], importlib_fail[1]:
            result = ops_headroom.check_solver_drift(self.root, manifest=manifest)
            self.assertEqual(result["status"], "missing_package")

    def test_storage_and_quota_probe_fallbacks(self) -> None:
        with mock.patch("shutil.disk_usage", side_effect=OSError("no disk")), mock.patch(
            "os.statvfs", side_effect=OSError("no statvfs"), create=True
        ):
            probes = ops_headroom.storage_and_quota_probes(self.root)
            self.assertIsNone(probes["free_disk_mb"])
            self.assertIsNone(probes["inode_usage_pct"])
            self.assertFalse(probes["storage_pressure_warning"])
            self.assertFalse(probes["quota_backoff_warning"])

    def test_storage_pressure_and_quota_warning_flags(self) -> None:
        state = self.root / "state"
        state.mkdir()
        (state / "relay_state.json").write_text(
            json.dumps(
                {
                    "instabox_circuit_open": True,
                    "instabox_last_failure_code": "machine_cooldown",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            ops_headroom,
            "_disk_metrics",
            return_value={
                "total_mb": 1000.0,
                "free_mb": 50.0,
                "usage_pct": 95.0,
                "inode_usage_pct": 96.0,
            },
        ), mock.patch.dict(
            os.environ,
            {"SASK_GITHUB_RATE_REMAINING": "50", "SASK_INSTABOX_AUTH_WARNING": "1"},
            clear=False,
        ):
            probes = ops_headroom.storage_and_quota_probes(self.root)
            self.assertTrue(probes["storage_pressure_warning"])
            self.assertTrue(probes["quota_backoff_warning"])
            self.assertTrue(probes["github_rate_limit_warning"])
        self.assertNotIn("token", json.dumps(probes).lower())


class TestTranslationParityAndEscalation(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_detects_translation_semantic_mismatch(self) -> None:
        def bogus(task):
            return {
                "outcome": "proved"
                if task["id"] == "rational_identity_false"
                else "out_of_fragment"
            }

        result = translation_parity.run_parity_checks(
            self.root, evaluators={"egraph_engine": bogus}
        )
        self.assertTrue(result["translation_semantic_mismatch"])
        self.assertIn("rational_identity_false", result["mismatches"])
        check = next(c for c in result["checks"] if c["id"] == "rational_identity_false")
        self.assertEqual(check["reason"], "translation_semantic_mismatch")
        self.assertEqual(check["decisive_outcomes"]["egraph_engine"], "proved")

    def test_local_available_backends_are_consistent(self) -> None:
        result = translation_parity.run_parity_checks(self.root)
        self.assertFalse(result["translation_semantic_mismatch"])
        self.assertIn("stdlib_exact", result["checked_backends"])

    def test_requires_sat_cp_sat_over_z3_escalation_counter(self) -> None:
        snap = {
            "backends": [
                {
                    "name": "z3-solver",
                    "domain": ["logic"],
                    "variant": ["smt_lia"],
                    "available": True,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "z3"},
                },
                {
                    "name": "python-sat",
                    "domain": ["boolean"],
                    "variant": ["cnf_sat"],
                    "available": False,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "pysat"},
                },
                {
                    "name": "ortools",
                    "domain": ["constraint"],
                    "variant": ["cp_sat", "integer_linear"],
                    "available": False,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "ortools"},
                },
            ],
            "domain_variant_coverage": {
                "required": [
                    ["boolean", "cnf_sat"],
                    ["constraint", "cp_sat"],
                    ["constraint", "integer_linear"],
                ],
                "covered": [],
                "ratio": 0.0,
            },
        }
        first = solver_factory.detect_gaps(
            repo_root=self.root, synthesize=False, registry_snapshot=snap
        )
        self.assertEqual(first[solver_factory.ESCALATION_COUNTER_KEY], 3)
        second = solver_factory.detect_gaps(
            repo_root=self.root, synthesize=False, registry_snapshot=snap
        )
        self.assertEqual(second[solver_factory.ESCALATION_COUNTER_KEY], 6)
        saved = json.loads(
            (self.root / "state" / "solver_gaps.json").read_text("utf-8")
        )
        self.assertEqual(
            saved["escalation_counters"][solver_factory.ESCALATION_COUNTER_KEY], 6
        )
        for gap in saved["gaps"]:
            if gap["reason"] in (
                "optional_package_missing:python-sat",
                "optional_package_missing:ortools",
            ):
                self.assertTrue(gap.get("deferred"))

    def test_escalation_counter_paused_without_z3(self) -> None:
        snap = {
            "backends": [
                {
                    "name": "z3-solver",
                    "domain": ["logic"],
                    "variant": ["smt_lia"],
                    "available": False,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "z3"},
                },
                {
                    "name": "ortools",
                    "domain": ["constraint"],
                    "variant": ["cp_sat"],
                    "available": False,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "ortools"},
                },
            ],
            "domain_variant_coverage": {
                "required": [["constraint", "cp_sat"]],
                "covered": [],
                "ratio": 0.0,
            },
        }
        result = solver_factory.detect_gaps(
            repo_root=self.root, synthesize=False, registry_snapshot=snap
        )
        self.assertEqual(result[solver_factory.ESCALATION_COUNTER_KEY], 0)


if __name__ == "__main__":
    unittest.main()
