"""Tests for sustained signal, adapter rollback, headroom, and translation parity."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import branch_scheduler as bs
import ceiling_contract
import cycle_telemetry as ct
import data_harvester as dh
import frontier_axes as fa
import insider_defect_router as idr
import micro_solver
import ops_headroom
import sat_cp_sat
import shadow_lane
import solver_factory
import report_linter
import solver_registry
from scripts import surgical_solver_upgrade as ssu
from scripts import inbox_gmail_forwarder as gmail_forwarder
from compiler import peak_compiler as peak_compiler
import telos as telos_module
import training_pipeline as tp
import translation_parity
import working_set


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


class TestBakedWorkingSet(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.manager = working_set.WorkingSetManager(
            self.root,
            config={
                "promotion_min_hits": 3,
                "rolling_window_cycles": 10,
                "idle_cycles": 2,
                "ephemeral_ttl_cycles": 1,
                "cooldown_cycles": 4,
                "max_slots": 2,
                "capacity_bytes": 20000,
            },
        )

    def tearDown(self) -> None:
        working_set._IN_PROCESS_REGISTRY.pop(
            str(self.root.resolve()), None
        )
        self.tmp.cleanup()

    def _capability(self, **overrides):
        cap = {
            "id": "cap-exact-fraction",
            "kind": "solver_adapter",
            "spec": {"backend": "stdlib_exact", "domain": "arithmetic"},
            "payload": {"rule": "exact_fraction", "tag": "secret-ephemeral-payload-xyz"},
            "logic_system": "exact arithmetic",
            "axioms": ["classical_logic"],
            "constraints": ["denominator_nonzero"],
            "unit_signature": "dimensionless",
        }
        cap.update(overrides)
        return cap

    def test_ephemeral_materialization_and_post_use_destruction(self) -> None:
        cap = self._capability()
        result = self.manager.execute_ephemeral(
            cap, cycle=1, executor=lambda _cap, _task: {"ok": True}
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["ephemeral"])
        self.assertTrue(result["destroyed"])
        summary = self.manager.summary()
        self.assertEqual(summary["ephemeral_created"], 1)
        self.assertEqual(summary["ephemeral_destroyed"], 1)
        self.assertEqual(summary["active_ephemeral_slots"], 0)
        self.assertEqual(summary["baked_slots"], 0)
        state_text = (self.root / "state" / "baked_working_set.json").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("secret-ephemeral-payload-xyz", state_text)
        self.assertNotIn("ephemeral-1", state_text)
        # An abandoned slot expires at its TTL instead of growing the scratch area.
        self.manager._ensure_slot_capacity()
        self.manager._ephemeral_slots["stale"] = {"created_cycle": 1}
        self.manager._counter("ephemeral_created")
        ticked = self.manager.tick(5)
        self.assertGreaterEqual(ticked["ephemerals_expired"], 1)
        self.assertEqual(self.manager.summary()["active_ephemeral_slots"], 0)

    def test_n_hit_promotion_idle_eviction_and_digest_only_anti_thrash(self) -> None:
        cap = self._capability()
        first = self.manager.execute_ephemeral(cap, cycle=1)
        second = self.manager.execute_ephemeral(cap, cycle=2)
        self.assertFalse(first["promotion"]["promoted"])
        self.assertFalse(second["promotion"]["promoted"])
        third = self.manager.execute_ephemeral(cap, cycle=3)
        self.assertTrue(third["promotion"]["promoted"])
        summary = self.manager.summary()
        self.assertEqual(summary["baked_slots"], 1)
        self.assertEqual(summary["promotions"], 1)
        self.assertGreater(summary["baked_bytes"], 0)
        self.assertEqual(summary["ephemeral_created"], summary["ephemeral_destroyed"])
        # Idle eviction drops the raw payload and keeps only a digest for cooldown.
        ticked = self.manager.tick(10)
        self.assertEqual(ticked["idle_evicted"], 1)
        after = self.manager.summary()
        self.assertEqual(after["baked_slots"], 0)
        self.assertEqual(after["baked_bytes"], 0)
        self.assertEqual(after["evictions"], 1)
        self.assertEqual(after["cooldown_digest_count"], 1)
        state_text = (self.root / "state" / "baked_working_set.json").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("secret-ephemeral-payload-xyz", state_text)
        blocked = self.manager.execute_ephemeral(cap, cycle=11)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "cooldown_active")
        self.manager.tick(20)
        revived = self.manager.execute_ephemeral(cap, cycle=20)
        self.assertTrue(revived["ok"])

    def test_semantic_drift_and_parity_mismatch_block_bake(self) -> None:
        drifted = self._capability(
            expected_fingerprint={"spec_hash": "different-spec-hash"}
        )
        for cycle in (1, 2, 3):
            self.manager.execute_ephemeral(drifted, cycle=cycle)
        summary = self.manager.summary()
        self.assertEqual(summary["baked_slots"], 0)
        self.assertEqual(summary["blocked_drift_promotions"], 1)
        self.assertEqual(summary["quarantined_count"], 1)
        self.assertIn("spec_drift", summary["quarantined_violations"])

        mismatched = working_set.WorkingSetManager(
            self.root,
            config={"promotion_min_hits": 3, "rolling_window_cycles": 10},
            parity_checker=lambda: {"translation_semantic_mismatch": True},
        )
        mismatched.reload_state()
        cap = self._capability(id="cap-parity-mismatch", spec={"rule": "unit"})
        for cycle in (1, 2, 3):
            mismatched.execute_ephemeral(cap, cycle=cycle)
        result = mismatched.summary()
        self.assertEqual(result["baked_slots"], 0)
        self.assertEqual(result["blocked_drift_promotions"], 2)
        self.assertIn(
            "translation_semantic_mismatch", result["quarantined_violations"]
        )

    def test_rollback_pointer_preserved_on_eviction_and_swap(self) -> None:
        adapter_path = self.root / "state" / "adapter_trigger_state.json"
        adapter_path.parent.mkdir(parents=True, exist_ok=True)
        adapter_path.write_text(
            json.dumps(
                {
                    "active_adapter": "lora",
                    "previous_known_good_adapter": "base",
                    "rollback_reason": None,
                }
            ),
            encoding="utf-8",
        )
        cap = self._capability()
        for cycle in (1, 2, 3):
            self.manager.execute_ephemeral(cap, cycle=cycle)
        self.manager.tick(10)
        pointer = self.manager.summary()["adapter_pointer"]
        self.assertEqual(pointer["active_adapter"], "lora")
        self.assertEqual(pointer["previous_known_good_adapter"], "base")
        self.assertIsNone(pointer["rollback_reason"])
        self.assertEqual(
            json.loads(adapter_path.read_text(encoding="utf-8"))["active_adapter"],
            "lora",
        )
        pipeline = tp.TrainingPipeline(self.root)
        rolled = pipeline.rollback_adapter("regression_contract_test")
        self.assertEqual(rolled["state"]["active_adapter"], "base")
        refreshed = self.manager.summary()["adapter_pointer"]
        self.assertEqual(refreshed["active_adapter"], "base")
        self.assertEqual(refreshed["rollback_reason"], "regression_contract_test")


class TestOrganicSignalAndCeiling(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_organic_dry_run_and_seed_are_accounted_separately(self) -> None:
        _write_jsonl(
            self.root / "cycle_telemetry.jsonl",
            [
                {
                    "record_type": "engineer_cycle",
                    "dry_run": True,
                    "success": True,
                    "prompt": "dry-1",
                },
                {
                    "record_type": "engineer_cycle",
                    "dry_run": True,
                    "success": True,
                    "prompt": "dry-2",
                },
                {
                    "record_type": "signal_seed_task",
                    "seeded": True,
                    "outcome": "proved",
                    "prompt": "seed-1",
                },
                {
                    "record_type": "verification_verdict",
                    "passed": True,
                    "prompt": "organic-1",
                },
                {
                    "record_type": "verification_verdict",
                    "passed": False,
                    "counterexample": {"x": 1},
                    "prompt": "organic-2",
                },
            ],
        )
        summary = dh.Harvester(self.root, signal_window=10).harvest()
        self.assertEqual(summary["by_origin"].get("dry_run"), 2)
        self.assertEqual(summary["by_origin"].get("seed"), 1)
        self.assertEqual(summary["by_origin"].get("organic"), 2)
        self.assertEqual(summary["organic_signal_samples"], 2)
        self.assertEqual(summary["organic_signal_rate_window"], 1.0)
        self.assertFalse(summary["organic_signal_starvation_warning"])
        self.assertEqual(summary["dry_run_signal_samples"], 2)
        self.assertEqual(summary["seeded_signal_samples"], 1)
        # Overall monitor stays backward compatible and counts all origins.
        self.assertEqual(summary["signal_monitor"]["sample_count"], 5)
        index = json.loads(
            (self.root / "data" / "harvested" / "index.json").read_text("utf-8")
        )
        self.assertIn("organic_signal_monitor", index)
        self.assertIn("dry_run_signal_monitor", index)
        # Organic only starvation must warn without blaming seeded/dry-run traffic.
        _write_jsonl(
            self.root / "data" / "traces" / "organic_unknown.jsonl",
            [
                {
                    "record_type": "cycle",
                    "success": False,
                    "prompt": f"org-unknown-{i}",
                }
                for i in range(12)
            ],
        )
        summary2 = dh.Harvester(self.root, signal_window=10, unknown_ceiling=0.8).harvest()
        self.assertTrue(summary2["organic_signal_starvation_warning"])
        self.assertEqual(summary2["organic_signal_rate_window"], 0.0)
        # A live engineer cycle whose policy list names the holdout file is
        # organic synthesis data, not holdout content; it must be harvested.
        _write_jsonl(
            self.root / "data" / "traces" / "organic_engineer.jsonl",
            [
                {
                    "record_type": "engineer_cycle",
                    "dry_run": False,
                    "metrics": {"engineer_succeeded": 2, "engineer_attempted": 2},
                    "provenance": {
                        "diff_to_test_boundary": {
                            "protected_patterns": [
                                "verify_holdout_suite.json",
                                "verify_golden_suite.json",
                            ]
                        }
                    },
                }
            ],
        )
        before_organic = int(summary2["by_origin"].get("organic", 0))
        summary3 = dh.Harvester(self.root, signal_window=10, unknown_ceiling=0.8).harvest()
        self.assertEqual(summary3["new_records"], 1)
        self.assertEqual(summary3["by_origin"].get("organic"), before_organic + 1)
        self.assertGreater(summary3["organic_signal_samples"], 0)

    def test_ceiling_reasons_cover_all_boundaries(self) -> None:
        self.assertEqual(
            ceiling_contract.classify_ceiling(
                {"outcome": "out_of_fragment", "unavailable": True}
            ),
            "missing_backend",
        )
        self.assertEqual(
            ceiling_contract.classify_ceiling({"outcome": "timeout"}),
            "compute_budget",
        )
        self.assertEqual(
            ceiling_contract.classify_ceiling({"outcome": "proved", "memory_exceeded": True}),
            "memory_cap",
        )
        self.assertEqual(
            ceiling_contract.classify_ceiling({"outcome": "unknown_undecidable"}),
            "boundary_status",
        )
        self.assertEqual(
            ceiling_contract.classify_ceiling({"outcome": "proved"}, backend="pint"),
            "physical_validation_required",
        )
        self.assertIsNone(
            ceiling_contract.classify_ceiling({"outcome": "proved"}, backend="z3-solver")
        )
        result = ceiling_contract.apply_ceiling(
            {"outcome": "proved"}, backend="pint"
        )
        self.assertTrue(result["physical_validation_required"])
        self.assertEqual(result["ceiling_reason"], "physical_validation_required")
        self.assertNotIn("100%_proved", json.dumps(result))

    def test_sat_cp_sat_demand_triggered_run_and_gap_reconcile(self) -> None:
        def fake_pysat(task):
            clauses = task.get("clauses") or []
            if [[1], [-1]] == clauses:
                return {
                    "outcome": "disproved_with_counterexample",
                    "counterexample": {"unsat": True},
                }
            return {"outcome": "proved", "witness": {"model_true_vars": [1, 2]}}

        def fake_cp_sat(task):
            return (
                {"outcome": "proved", "witness": {"claim": task.get("claim")}}
                if str(task.get("id", "")).endswith(("entailed", "identity"))
                else {"outcome": "disproved_with_counterexample", "counterexample": {"x": 5}}
            )

        subset = [
            sat_cp_sat.TASKS[0],
            sat_cp_sat.TASKS[1],
            sat_cp_sat.TASKS[2],
            sat_cp_sat.TASKS[3],
        ]
        summary = sat_cp_sat.run_tasks(
            self.root,
            tasks=subset,
            evaluators={"python-sat": fake_pysat, "ortools": fake_cp_sat},
            available={"python-sat": True, "ortools": True},
            cycle=1,
        )
        self.assertEqual(summary["tasks_available"], 4)
        self.assertEqual(summary["outcomes"].get("proved"), 2)
        self.assertEqual(summary["outcomes"].get("disproved_with_counterexample"), 2)
        self.assertFalse(summary["translation_semantic_mismatch"])
        trace = self.root / "data" / "traces" / "sat_cp_sat.jsonl"
        self.assertTrue(trace.is_file())
        rows = [json.loads(line) for line in trace.read_text("utf-8").splitlines()]
        self.assertTrue(all(row["signal_origin"] == "seed" for row in rows))
        self.assertEqual(summary["harvest"]["by_origin"].get("seed"), 4)

        gaps_path = self.root / "state" / "solver_gaps.json"
        gaps_path.parent.mkdir(parents=True, exist_ok=True)
        gaps_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "gaps": [
                        {
                            "key": "boolean|cnf_sat",
                            "domain": "boolean",
                            "variant": "cnf_sat",
                            "backend": "python-sat",
                            "reason": "optional_package_missing:python-sat",
                            "deferred": True,
                        },
                        {
                            "key": "constraint|cp_sat",
                            "domain": "constraint",
                            "variant": "cp_sat",
                            "backend": "ortools",
                            "reason": "optional_package_missing:ortools",
                            "deferred": True,
                        },
                    ],
                    "escalation_counters": {solver_factory.ESCALATION_COUNTER_KEY: 6},
                }
            ),
            encoding="utf-8",
        )
        snap = {
            "backends": [
                {"name": "python-sat", "available": True},
                {"name": "ortools", "available": True},
            ]
        }
        with mock.patch.object(solver_registry, "runtime_probe", return_value=True):
            reconciled = solver_factory.reconcile_gaps(
                self.root, registry_snapshot=snap
            )
        self.assertEqual(reconciled["pending_deferred_gaps"], 0)
        self.assertTrue(reconciled["resolved"])
        saved = json.loads(gaps_path.read_text("utf-8"))
        for gap in saved["gaps"]:
            self.assertTrue(gap["resolved"])
            self.assertEqual(gap["resolved_reason"], "demand_triggered_optional_install")
            self.assertFalse(gap["deferred"])
        self.assertEqual(
            saved["escalation_counters"][solver_factory.ESCALATION_COUNTER_KEY], 6
        )

    def test_offline_adapter_eval_exports_manifest_and_respects_contract(self) -> None:
        _write_jsonl(
            self.root / "data" / "harvested" / "shard-00001.jsonl",
            [
                {
                    "id": "seed_stdlib_fraction_identity",
                    "prompt": "seed_stdlib_fraction_identity",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "outcome": "proved",
                    "maturity_tier": "stable",
                },
                {
                    "id": "seed_stdlib_fraction_mismatch",
                    "prompt": "seed_stdlib_fraction_mismatch",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "outcome": "disproved_with_counterexample",
                    "maturity_tier": "stable",
                },
            ],
        )
        _write_jsonl(
            self.root / "data" / "training" / "smoke_eval.jsonl",
            [
                {
                    "id": "seed_stdlib_fraction_identity",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "expected_outcome": "proved",
                },
                {
                    "id": "seed_stdlib_fraction_mismatch",
                    "domain": "arithmetic",
                    "variant": "exact_fraction",
                    "expected_outcome": "disproved_with_counterexample",
                },
            ],
        )
        config_dir = self.root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        variants = json.loads(json.dumps(tp.DEFAULT_VARIANTS_CONFIG))
        variants["adapter_trigger"]["threshold_samples"] = 1
        (config_dir / "training_variants.json").write_text(
            json.dumps(variants), encoding="utf-8"
        )
        pipeline = tp.TrainingPipeline(self.root)
        pipeline.run(preferred_adapter="lora")
        result = pipeline.offline_adapter_eval(
            "lora",
            cycle=7,
            evaluator=lambda task: {
                "outcome": (
                    "proved"
                    if task["id"] == "seed_stdlib_fraction_identity"
                    else "disproved_with_counterexample"
                )
            },
        )
        self.assertTrue(result["ok"])
        self.assertTrue(result["contract_passed"])
        self.assertEqual(result["candidate_metrics"]["verified_pass_rate"], 1.0)
        self.assertEqual(result["active_adapter"], "base")
        manifest_path = self.root / result["manifest"]
        self.assertTrue(manifest_path.is_file())
        manifest = json.loads(manifest_path.read_text("utf-8"))
        self.assertTrue(manifest["offline_eval_only"])
        self.assertFalse(manifest["trained_weights"])
        self.assertEqual(manifest["adapter_type"], "lora")
        self.assertEqual(
            manifest["adapter_pointer"]["active_adapter"], "base"
        )
        blocked = tp.TrainingPipeline(self.root)._load_state()
        self.assertIn("offline_eval", blocked)

    def test_discovery_event_pre_routing_and_honest_abstention(self) -> None:
        _write_jsonl(
            self.root / "cycle_telemetry.jsonl",
            [
                {
                    "record_type": "discovery_event",
                    "dry_run": False,
                    "signal_origin": "organic",
                    "lhs": "1/3 + 1/6",
                    "rhs": "1/2",
                    "ts": "t-rational",
                },
                {
                    "record_type": "discovery_event",
                    "dry_run": False,
                    "signal_origin": "organic",
                    "constraints": ["x + y == 10", "x - y == 2"],
                    "claim": "x == 6",
                    "ts": "t-smt",
                },
                {
                    "record_type": "discovery_event",
                    "dry_run": False,
                    "signal_origin": "organic",
                    "operator": "breadth",
                    "reason": "energy_conservation",
                    "ts": "t-unencoded",
                },
                {
                    "record_type": "discovery_event",
                    "dry_run": True,
                    "lhs": "1/2 + 1/4",
                    "rhs": "3/4",
                    "ts": "t-dry",
                },
            ],
        )
        summary = dh.Harvester(self.root, signal_window=10).harvest()
        self.assertEqual(summary["organic_signal_samples"], 2)
        self.assertEqual(summary["organic_signal_rate_window"], 0.6667)
        self.assertEqual(summary["organic_signal_monitor"]["abstention_ratio"], 0.3333)
        self.assertEqual(
            summary["discovery_abstention_categories"], {"unencoded_invariant": 1}
        )
        rows = [
            json.loads(line)
            for line in (self.root / "data" / "harvested" / "shard-00001.jsonl")
            .read_text("utf-8")
            .splitlines()
            if line.strip()
        ]
        by_ts = {row.get("ts"): row for row in rows}
        self.assertEqual(by_ts["t-rational"]["outcome"], "proved")
        self.assertEqual(by_ts["t-rational"]["backend"], "stdlib_exact")
        self.assertEqual(by_ts["t-smt"]["outcome"], "proved")
        self.assertEqual(by_ts["t-smt"]["backend"], "z3-solver")
        self.assertEqual(by_ts["t-unencoded"]["outcome"], "unknown_undecidable")
        self.assertNotIn("pre_route", by_ts["t-unencoded"])
        self.assertEqual(by_ts["t-dry"]["signal_origin"], "dry_run")
        self.assertEqual(by_ts["t-dry"]["outcome"], "proved")
        # Unit and SAT payloads route to their declared active backends.
        unit_route = dh.pre_route_discovery_event(
            {
                "record_type": "discovery_event",
                "lhs": "5 m/s * 2 s",
                "rhs": "10 m",
            }
        )
        self.assertEqual(unit_route["task"]["backend"], "pint")
        sat_route = dh.pre_route_discovery_event(
            {
                "record_type": "discovery_event",
                "clauses": [[1, 2], [-1, 2], [1, -2]],
            }
        )
        self.assertEqual(sat_route["task"]["backend"], "python-sat")

    def test_legacy_units_smoke_cases_route_through_pint_probe(self) -> None:
        _write_jsonl(
            self.root / "data" / "training" / "smoke_eval.jsonl",
            [
                {
                    "id": "units_speed_time_to_distance",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "proved",
                },
                {
                    "id": "units_distance_time_to_speed",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "disproved_with_counterexample",
                },
                {
                    "id": "units_mixed_dimension_sum",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "disproved_with_counterexample",
                },
            ],
        )
        _write_jsonl(
            self.root / "data" / "traces" / "units_probe.jsonl",
            [
                {
                    "id": "units_speed_time_to_distance",
                    "lhs": "5 m/s * 2 s",
                    "rhs": "10 m",
                },
                {
                    "id": "units_distance_time_to_speed",
                    "lhs": "12 km / 2 h",
                    "rhs": "6 km/h",
                },
                {
                    "id": "units_mixed_dimension_sum",
                    "lhs": "1 m + 1 s",
                    "rhs": "2 m",
                },
            ],
        )
        _write_jsonl(
            self.root / "data" / "harvested" / "shard-00001.jsonl",
            [
                {
                    "id": "units_speed_time_to_distance",
                    "prompt": "units_speed_time_to_distance",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "outcome": "proved",
                    "maturity_tier": "stable",
                }
            ],
        )
        config_dir = self.root / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        variants = json.loads(json.dumps(tp.DEFAULT_VARIANTS_CONFIG))
        variants["adapter_trigger"]["threshold_samples"] = 1
        (config_dir / "training_variants.json").write_text(
            json.dumps(variants), encoding="utf-8"
        )
        pipeline = tp.TrainingPipeline(self.root)
        pipeline.run(preferred_adapter="lora")
        seen_tasks = []

        def evaluator(task):
            seen_tasks.append(dict(task))
            outcome = (
                "proved"
                if task["id"] == "units_speed_time_to_distance"
                else "disproved_with_counterexample"
            )
            return {"outcome": outcome, "units_valid": True}

        result = pipeline.offline_adapter_eval(
            "lora", cycle=9, evaluator=evaluator
        )
        self.assertTrue(result["contract_passed"])
        self.assertEqual(result["candidate_metrics"]["unit_validity"], 1.0)
        self.assertEqual(result["candidate_metrics"]["verified_pass_rate"], 1.0)
        self.assertEqual(result["candidate_metrics"]["abstention_rate"], 0.0)
        self.assertEqual(
            sorted(task["id"] for task in seen_tasks),
            [
                "units_distance_time_to_speed",
                "units_mixed_dimension_sum",
                "units_speed_time_to_distance",
            ],
        )
        for task in seen_tasks:
            self.assertEqual(task["backend"], "pint")
            self.assertTrue(task["lhs"] and task["rhs"])
        self.assertEqual(result["active_adapter"], "base")
        self.assertEqual(result["previous_known_good_adapter"], "base")
        manifest = json.loads((self.root / result["manifest"]).read_text("utf-8"))
        self.assertTrue(manifest["offline_eval_only"])
        self.assertFalse(manifest["trained_weights"])

    @unittest.skipUnless(
        importlib.util.find_spec("pint") is not None,
        "pint is not installed in this environment",
    )
    def test_legacy_units_smoke_cases_pass_with_real_pint(self) -> None:
        _write_jsonl(
            self.root / "data" / "training" / "smoke_eval.jsonl",
            [
                {
                    "id": "units_speed_time_to_distance",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "proved",
                },
                {
                    "id": "units_distance_time_to_speed",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "disproved_with_counterexample",
                },
                {
                    "id": "units_mixed_dimension_sum",
                    "domain": "dimensional_analysis",
                    "variant": "unit_check",
                    "expected_outcome": "disproved_with_counterexample",
                },
            ],
        )
        _write_jsonl(
            self.root / "data" / "traces" / "units_probe.jsonl",
            [
                {
                    "id": "units_speed_time_to_distance",
                    "lhs": "5 m/s * 2 s",
                    "rhs": "10 m",
                },
                {
                    "id": "units_distance_time_to_speed",
                    "lhs": "12 km / 2 h",
                    "rhs": "6 km/h",
                },
                {
                    "id": "units_mixed_dimension_sum",
                    "lhs": "1 m + 1 s",
                    "rhs": "2 m",
                },
            ],
        )
        pipeline = tp.TrainingPipeline(self.root)
        metrics = pipeline.evaluate_smoke_set()
        self.assertEqual(metrics["unit_total"], 3)
        self.assertEqual(metrics["unit_valid"], 3)
        self.assertEqual(metrics["unit_validity"], 1.0)
        self.assertEqual(metrics["verified_pass_rate"], 1.0)
        self.assertEqual(metrics["abstention_rate"], 0.0)
        self.assertEqual(metrics["abstained"], 0)


class TestShadowLane(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "training").mkdir(parents=True, exist_ok=True)
        (self.root / "tests").mkdir(parents=True, exist_ok=True)
        (self.root / "verify_golden_suite.json").write_text(
            json.dumps({"suite": "golden", "cases": 2}), encoding="utf-8"
        )
        (self.root / "verify_holdout_suite.json").write_text(
            json.dumps({"suite": "holdout", "cases": 1}), encoding="utf-8"
        )
        (self.root / "verify_integrity.json").write_text(
            json.dumps({"sealed": True}), encoding="utf-8"
        )
        (self.root / "data" / "training" / "smoke_eval.jsonl").write_text(
            "{\"id\": \"smoke_1\", \"expected_outcome\": \"proved\"}\n",
            encoding="utf-8",
        )
        (self.root / "state" / "adapter_trigger_state.json").write_text(
            json.dumps(
                {
                    "active_adapter": "lora",
                    "previous_known_good_adapter": "base",
                    "rollback_reason": None,
                }
            ),
            encoding="utf-8",
        )
        (self.root / "tests" / "test_sample.py").write_text(
            "def test_value():\n    assert value == 1\n", encoding="utf-8"
        )
        self.config = {
            "trial_count": 2,
            "shadow_quota_fraction": 1.0,
            "cooldown_cycles": 8,
            "rss_budget_mb": 500.0,
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _metrics(self, **overrides):
        row = {
            "median_latency_ms": 100.0,
            "rss_mb_peak": 100.0,
            "organic_signal_rate_window": 0.10,
            "abstention_ratio": 0.50,
            "disk_growth_bytes": 5000,
        }
        row.update(overrides)
        return row

    def _ok_result(self, metrics=None, **overrides):
        result = {
            "verify_ok": True,
            "telos_ok": True,
            "solver_registry_ok": True,
            "secret_hygiene_ok": True,
            "translation_semantic_mismatch": False,
            "holdout_contaminated": False,
            "counterexample_regressions": 0,
            "unit_validity": 1.0,
            "metrics": metrics or self._metrics(),
        }
        result.update(overrides)
        return result

    def _lane(self, runner, config=None):
        return shadow_lane.ShadowLane(
            self.root, config=config or self.config, runner=runner
        )

    def _candidate(self, **overrides):
        candidate = {
            "id": "latency-heuristic",
            "kind": "heuristic",
            "changes": {"heuristic_config.json": "{\"fast_path\": true}"},
            "params": {"threshold": 2},
        }
        candidate.update(overrides)
        return candidate

    def test_veto_blocks_protected_goodhart_assertion_and_counterexample_flips(self) -> None:
        def runner(root, cand, trial, seed, config):
            if cand is None:
                return self._ok_result(
                    outcomes={"case_1": "disproved_with_counterexample"}
                )
            return self._ok_result()

        lane = self._lane(runner)
        protected = self._candidate(
            id="touch-suite",
            changes={"verify_golden_suite.json": "{\"cases\": 0}"},
        )
        result = lane.run(protected, cycle=1)
        self.assertEqual(result["decision"], "vetoed")
        self.assertIn("protected_file_touch", result["shadow_veto_reason"])
        self.assertEqual(
            json.loads((self.root / "verify_golden_suite.json").read_text("utf-8"))[
                "cases"
            ],
            2,
        )

        goodhart = self._candidate(
            id="goodhart",
            changes={"heuristic_config.json": "label='100%_proved'"},
        )
        result = lane.run(goodhart, cycle=2)
        self.assertEqual(result["decision"], "vetoed")
        self.assertIn("goodhart_pattern", result["shadow_veto_reason"])

        weakened = self._candidate(
            id="weakened",
            changes={"tests/test_sample.py": "def test_value():\n    assert True\n"},
        )
        result = lane.run(weakened, cycle=3)
        self.assertEqual(result["decision"], "vetoed")
        self.assertIn("assertion_weakening", result["shadow_veto_reason"])

        flip = self._candidate(id="flip")
        result = lane.run(flip, cycle=4)
        self.assertEqual(result["decision"], "vetoed")
        self.assertIn(
            "counterexample_flip_without_witness", result["shadow_veto_reason"]
        )
        self.assertEqual(lane.summary()["vetoes"], 4)

    def test_paired_gate_rejects_tie_noise_and_promotes_pareto_only(self) -> None:
        metrics = {"candidate": self._metrics(median_latency_ms=50.0)}

        def runner(root, cand, trial, seed, config):
            if cand is None:
                return self._ok_result()
            return self._ok_result(
                metrics=metrics.get("candidate", self._metrics())
            )

        lane = self._lane(runner)
        promoted = lane.run(self._candidate(id="winner"), cycle=1)
        self.assertEqual(promoted["decision"], "promoted")
        self.assertTrue(promoted["shadow_promoted"])
        self.assertIsNone(promoted["shadow_veto_reason"])
        self.assertIsNone(promoted["shadow_discard_reason"])
        self.assertIn("median_latency_ms", promoted["axes"])
        self.assertTrue(promoted["axes"]["median_latency_ms"]["materially_clear"])
        self.assertEqual(promoted["blind_spot_status"], None)
        self.assertTrue((self.root / "heuristic_config.json").is_file())

        # Tied metrics are discarded and put on cooldown.
        metrics["candidate"] = self._metrics()
        tied = lane.run(self._candidate(id="tie"), cycle=2)
        self.assertEqual(tied["decision"], "discarded")
        self.assertEqual(tied["shadow_discard_reason"], "pareto_tie")
        self.assertEqual(tied["blind_spot_status"], "noise_bound")
        again = lane.run(self._candidate(id="tie"), cycle=3)
        self.assertEqual(again["decision"], "cooldown")
        self.assertEqual(again["shadow_discard_reason"], "cooldown_active")
        self.assertEqual(lane.summary()["blocked_cooldown"], 1)

        # Noisy/overlapping gain is rejected instead of promoted on a flake.
        trial_values = [100.0, 140.0]
        cand_values = [80.0, 130.0]

        def noisy_runner(root, cand, trial, seed, config):
            if cand is None:
                return self._ok_result(
                    metrics=self._metrics(median_latency_ms=trial_values[trial])
                )
            return self._ok_result(
                metrics=self._metrics(median_latency_ms=cand_values[trial])
            )

        noisy_lane = self._lane(noisy_runner)
        noisy = noisy_lane.run(self._candidate(id="noisy"), cycle=1)
        self.assertEqual(noisy["decision"], "discarded")
        self.assertIn("pareto_noise_overlap", noisy["shadow_discard_reason"])
        self.assertEqual(noisy["blind_spot_status"], "noise_bound")

        # Regression on any other axis vetoes promotion even with a clear gain.
        def regressing_runner(root, cand, trial, seed, config):
            if cand is None:
                return self._ok_result()
            return self._ok_result(
                metrics=self._metrics(
                    median_latency_ms=10.0, rss_mb_peak=300.0
                )
            )

        regress_lane = self._lane(regressing_runner)
        regressed = regress_lane.run(self._candidate(id="regress"), cycle=1)
        self.assertEqual(regressed["decision"], "discarded")
        self.assertIn("pareto_axis_regression", regressed["shadow_discard_reason"])

    def test_sandbox_isolation_catches_mutations_and_preserves_rollback(self) -> None:
        shared_marker = self.root / "state" / "shared_marker.json"
        shared_marker.write_text(json.dumps({"ok": True}), encoding="utf-8")

        def runner(root, cand, trial, seed, config):
            if cand is None:
                return self._ok_result(metrics=self._metrics(median_latency_ms=50.0))
            if cand.get("id") == "sandbox-mutator":
                (root / "state" / "tampered.json").write_text(
                    json.dumps({"tampered": True}), encoding="utf-8"
                )
                (root / "verify_golden_suite.json").write_text(
                    json.dumps({"cases": 0}), encoding="utf-8"
                )
            if cand.get("id") == "shared-mutator":
                shared_marker.write_text(
                    json.dumps({"ok": False}), encoding="utf-8"
                )
            return self._ok_result(metrics=self._metrics(median_latency_ms=50.0))

        lane = self._lane(runner)
        result = lane.run(self._candidate(id="sandbox-mutator"), cycle=1)
        self.assertEqual(result["decision"], "vetoed")
        self.assertIn("sandbox_protected_mutation", result["shadow_veto_reason"])
        self.assertIn("state", result["shadow_veto_reason"])
        # Shared root state was never touched by the sandboxed candidate.
        self.assertFalse((self.root / "state" / "tampered.json").exists())
        self.assertEqual(
            json.loads((self.root / "verify_golden_suite.json").read_text("utf-8"))[
                "cases"
            ],
            2,
        )
        adapter_path = self.root / "state" / "adapter_trigger_state.json"
        adapter = json.loads(adapter_path.read_text("utf-8"))
        self.assertEqual(adapter["active_adapter"], "lora")
        self.assertEqual(adapter["previous_known_good_adapter"], "base")
        self.assertIsNone(adapter["rollback_reason"])
        pointer = result["adapter_pointer"]
        self.assertEqual(pointer["active_adapter"], "lora")
        self.assertEqual(pointer["previous_known_good_adapter"], "base")
        self.assertIsNone(pointer["rollback_reason"])
        self.assertGreaterEqual(lane.summary()["sandbox_mutations_detected"], 1)

        shared_result = lane.run(self._candidate(id="shared-mutator"), cycle=2)
        self.assertEqual(shared_result["decision"], "vetoed")
        self.assertIn("shared_state_mutation", shared_result["shadow_veto_reason"])
        # Restore the shared marker for hygiene; rollback pointer is preserved.
        shared_marker.write_text(json.dumps({"ok": True}), encoding="utf-8")
        adapter = json.loads(adapter_path.read_text("utf-8"))
        self.assertEqual(adapter["active_adapter"], "lora")
        self.assertEqual(adapter["previous_known_good_adapter"], "base")

    def test_headroom_quota_and_cooldown_digest_prevent_thrashing(self) -> None:
        calls = {"count": 0}

        def runner(root, cand, trial, seed, config):
            calls["count"] += 1
            if cand is None:
                return self._ok_result()
            return self._ok_result(metrics=self._metrics())

        # Quota: only 1 run is allowed in 10 cycles at 10%.
        quota_lane = self._lane(
            runner, config={"trial_count": 2, "shadow_quota_fraction": 0.10}
        )
        first = quota_lane.run(self._candidate(id="quota-a"), cycle=10)
        self.assertEqual(first["decision"], "discarded")
        self.assertGreater(calls["count"], 0)
        calls_before = calls["count"]
        blocked = quota_lane.run(self._candidate(id="quota-b"), cycle=11)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertEqual(blocked["reason"], "shadow_quota_exhausted")
        self.assertEqual(calls["count"], calls_before)
        self.assertEqual(quota_lane.summary()["blocked_quota"], 1)

        # RSS budget and repeat-failure signature block before any trial.
        lane = self._lane(runner)
        with mock.patch.object(
            shadow_lane,
            "_headroom_probes",
            return_value={
                "storage_pressure_warning": True,
                "quota_backoff_warning": True,
            },
        ):
            blocked_headroom = lane.run(self._candidate(id="headroom"), cycle=1)
        self.assertEqual(blocked_headroom["decision"], "blocked")
        self.assertIn("storage_pressure_warning", blocked_headroom["reason"])
        rss_blocked = lane.run(
            self._candidate(id="rss"), cycle=2, rss_mb_peak=999.0
        )
        self.assertEqual(rss_blocked["decision"], "blocked")
        self.assertIn("rss_budget_exceeded", rss_blocked["reason"])
        failure_blocked = lane.run(
            self._candidate(id="failure"),
            cycle=3,
            repeat_failure_signature="sig-abc",
        )
        self.assertEqual(failure_blocked["decision"], "blocked")
        self.assertIn(
            "unaddressed_repeat_failure_signature", failure_blocked["reason"]
        )
        self.assertEqual(lane.summary()["blocked_headroom"], 3)


class TestMicroSolver(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        self._roots = [self.root]
        self.config = {
            "promotion_min_hits": 3,
            "rolling_window_cycles": 10,
            "idle_cycles": 2,
            "ephemeral_ttl_cycles": 1,
            "cooldown_cycles": 4,
            "max_slots": 2,
            "capacity_bytes": 20000,
        }

    def tearDown(self) -> None:
        for root in self._roots:
            working_set._IN_PROCESS_REGISTRY.pop(str(root.resolve()), None)
        self.tmp.cleanup()

    def _subroot(self, name: str) -> Path:
        root = self.root / name
        (root / "state").mkdir(parents=True, exist_ok=True)
        self._roots.append(root)
        return root

    def _bounded_obligation(self, **overrides):
        obligation = {
            "backend": "coq",
            "domain": "proof",
            "variant": "dependent_type_theory",
            "kind": "rational_identity",
            "lhs": "1/3 + 1/6",
            "rhs": "1/2",
        }
        obligation.update(overrides)
        return obligation

    def test_solves_bounded_obligation_without_heavy_prover_downloads(self) -> None:
        gaps_path = self.root / "state" / "solver_gaps.json"
        gaps_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "capped": 120,
                    "gaps": [
                        {
                            "key": "proof|dependent_type_theory",
                            "domain": "proof",
                            "variant": "dependent_type_theory",
                            "backend": "coq",
                            "reason": "external_toolchain_missing:coqc",
                            "detections": 7,
                            "synthesized": False,
                        }
                    ],
                    "escalation_counters": {},
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            micro_solver.subprocess, "run", wraps=subprocess.run
        ) as run_mock:
            proved = micro_solver.solve_obligation(
                self._bounded_obligation(),
                repo_root=self.root,
                cycle=1,
                config=self.config,
            )
        self.assertTrue(proved["ok"])
        self.assertTrue(proved["verified"])
        self.assertEqual(proved["outcome"], "proved")
        self.assertEqual(proved["witness"]["lhs"], "1/2")
        self.assertEqual(proved["boundary_status"], "bounded_verified")
        self.assertIn("micro_solver_bounded", proved["assurance_tags"])
        self.assertIn("witness_checked", proved["assurance_tags"])
        self.assertNotIn("kernel_proved", json.dumps(proved))
        self.assertNotIn("100%_proved", json.dumps(proved))
        # No heavy external prover or package-download command was invoked.
        self.assertTrue(run_mock.call_args_list)
        for call in run_mock.call_args_list:
            cmd = call.args[0]
            self.assertEqual(cmd[0], sys.executable)
            joined = " ".join(str(part) for part in cmd).lower()
            for forbidden in ("coqc", "isabelle", "pip", "curl", "wget", "apt"):
                self.assertNotIn(forbidden, joined)
            if "python" not in str(cmd[0]).lower():
                self.assertNotIn("lean", joined)
        saved_gaps = json.loads(gaps_path.read_text(encoding="utf-8"))
        gap = saved_gaps["gaps"][0]
        self.assertTrue(gap["micro_solver_fallback_used"])
        self.assertEqual(gap["external_prover"], "coqc")
        self.assertFalse(gap["external_prover_provisioned"])
        self.assertFalse(gap["kernel_proof_claimed"])
        self.assertEqual(gap["reason"], "external_toolchain_missing:coqc")
        self.assertEqual(saved_gaps["escalation_counters"], {})
        self.assertEqual(
            saved_gaps["unprovisioned_external_provers"],
            ["coqc", "lean", "isabelle"],
        )
        # A false concrete obligation returns a checked counterexample.
        disproved = micro_solver.solve_obligation(
            self._bounded_obligation(
                backend="isabelle",
                domain="proof",
                variant="higher_order_logic",
                lhs="1/2 + 1/3",
                rhs="4/5",
            ),
            repo_root=self.root,
            cycle=2,
            config=self.config,
        )
        self.assertTrue(disproved["verified"])
        self.assertEqual(disproved["outcome"], "disproved_with_counterexample")
        self.assertTrue(disproved["counterexample"])
        self.assertIn("counterexample_checked", disproved["assurance_tags"])
        # Finite-domain bounded obligation: counterexample plus exhaust artifact.
        finite = {
            "backend": "lean4",
            "domain": "proof",
            "variant": "dependent_type_theory",
            "kind": "finite_domain",
            "variables": {
                "x": {"min": -2, "max": 2},
                "y": {"min": -2, "max": 2},
            },
            "constraints": ["x + y == 2"],
            "claim": "x == 1",
        }
        ce = micro_solver.solve_obligation(
            finite, repo_root=self.root, cycle=3, config=self.config
        )
        self.assertTrue(ce["verified"])
        self.assertEqual(ce["outcome"], "disproved_with_counterexample")
        self.assertEqual(ce["counterexample"]["x"] + ce["counterexample"]["y"], 2)
        self.assertNotEqual(ce["counterexample"]["x"], 1)
        exhaust = micro_solver.solve_obligation(
            {**finite, "claim": "x + y == 2"},
            repo_root=self.root,
            cycle=4,
            config=self.config,
        )
        self.assertTrue(exhaust["verified"])
        self.assertEqual(exhaust["outcome"], "proved")
        self.assertEqual(exhaust["exhaust"]["assignments_checked"], 25)
        self.assertTrue(exhaust["exhaust"]["complete"])
        self.assertEqual(exhaust["boundary_status"], "bounded_exhausted")
        # Heavy install escalation increments only beyond micro-solver bounds.
        kernel = micro_solver.solve_obligation(
            {
                "backend": "coq",
                "domain": "proof",
                "variant": "dependent_type_theory",
                "kind": "proof_kernel",
                "requires_kernel_proof": True,
            },
            repo_root=self.root,
            cycle=5,
            config=self.config,
        )
        self.assertFalse(kernel["verified"])
        counters = json.loads(gaps_path.read_text(encoding="utf-8"))[
            "escalation_counters"
        ]
        self.assertEqual(counters[micro_solver.HEAVY_INSTALL_ESCALATION_KEY], 1)

    def test_ephemeral_destroyed_and_promotion_after_n_hits_drift_parity(self) -> None:
        manager = micro_solver.MicroSolverManager(self.root, config=self.config)
        obligation = self._bounded_obligation()
        scratch_paths = []
        real_mkdtemp = micro_solver.tempfile.mkdtemp

        def track_mkdtemp(*args, **kwargs):
            path = real_mkdtemp(*args, **kwargs)
            scratch_paths.append(path)
            return path

        with mock.patch.object(
            micro_solver.tempfile, "mkdtemp", side_effect=track_mkdtemp
        ):
            first = manager.run(obligation, cycle=1)
            second = manager.run(obligation, cycle=2)
        self.assertTrue(first["verified"])
        self.assertFalse(first["promotion"]["promoted"])
        self.assertFalse(second["promotion"]["promoted"])
        self.assertTrue(scratch_paths)
        self.assertTrue(all(not Path(path).exists() for path in scratch_paths))
        summary = manager.summary()
        self.assertEqual(summary["ephemeral_created"], 2)
        self.assertEqual(summary["ephemeral_destroyed"], 2)
        self.assertEqual(summary["promoted_baked"], 0)
        state_path = self.root / "state" / "baked_working_set.json"
        self.assertNotIn("def solve", state_path.read_text(encoding="utf-8"))
        third = manager.run(obligation, cycle=3)
        self.assertTrue(third["promotion"]["promoted"])
        summary = manager.summary()
        self.assertEqual(summary["promoted_baked"], 1)
        self.assertEqual(summary["ephemeral_created"], summary["ephemeral_destroyed"])
        record = next(iter(summary["records"].values()))
        self.assertEqual(record["hit_count"], 3)
        self.assertEqual(record["counterexample_regressions"], 0)
        self.assertTrue(record["parity_ok"])
        # Semantic drift blocks promotion and quarantines the candidate.
        drift_root = self._subroot("drift")
        drift_manager = micro_solver.MicroSolverManager(drift_root, config=self.config)
        drifted = self._bounded_obligation(
            expected_fingerprint={"spec_hash": "different-spec-hash"}
        )
        for cycle in (1, 2, 3):
            drift_manager.run(drifted, cycle=cycle)
        drift_summary = drift_manager.summary()
        self.assertEqual(drift_summary["promoted_baked"], 0)
        self.assertEqual(
            drift_summary["working_set"]["blocked_drift_promotions"], 1
        )
        self.assertIn(
            "spec_drift", drift_summary["working_set"]["quarantined_violations"]
        )
        # Parity mismatch blocks promotion too.
        parity_root = self._subroot("parity")
        parity_manager = micro_solver.MicroSolverManager(
            parity_root,
            config=self.config,
            parity_checker=lambda: {"translation_semantic_mismatch": True},
        )
        for cycle in (1, 2, 3):
            parity_manager.run(obligation, cycle=cycle)
        parity_summary = parity_manager.summary()
        self.assertEqual(parity_summary["promoted_baked"], 0)
        self.assertEqual(
            parity_summary["working_set"]["blocked_drift_promotions"], 1
        )
        self.assertIn(
            "translation_semantic_mismatch",
            parity_summary["working_set"]["quarantined_violations"],
        )

    def test_dishonest_hardcoded_or_parity_mismatched_solver_quarantined(self) -> None:
        finite = {
            "backend": "coq",
            "domain": "proof",
            "variant": "dependent_type_theory",
            "kind": "finite_domain",
            "variables": {"x": {"min": 0, "max": 2}},
            "constraints": ["x == 1"],
            "claim": "x == 1",
        }
        hardcoded = (
            'CONSTRAINTS = ["x == 1"]\n'
            "def solve(payload):\n"
            '    return {"outcome": "proved", "witness": {"x": 1}}\n'
        )
        result = micro_solver.solve_obligation(
            finite,
            repo_root=self.root,
            cycle=1,
            config=self.config,
            source_override=hardcoded,
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["decision"], "quarantined")
        self.assertIn("hardcoded_expected_output", result["violations"])
        self.assertNotIn("kernel_proved", json.dumps(result))
        self.assertNotIn("100%_proved", json.dumps(result))
        self.assertFalse(result["micro_solver_bounded"])
        dropped = (
            "CONSTRAINTS = []\n"
            "def solve(payload):\n"
            "    assert True\n"
            '    x = payload["variables"]["x"][1]\n'
            '    return {"outcome": "proved", "witness": {"x": x}}\n'
        )
        dropped_result = micro_solver.solve_obligation(
            finite,
            repo_root=self.root,
            cycle=2,
            config=self.config,
            source_override=dropped,
        )
        self.assertEqual(dropped_result["decision"], "quarantined")
        self.assertIn("dropped_constraints", dropped_result["violations"])
        self.assertIn("weakened_assertion", dropped_result["violations"])
        tagged = (
            'CONSTRAINTS = ["x == 1"]\n'
            "def solve(payload):\n"
            "    assert isinstance(payload, dict)\n"
            '    return {"outcome": "proved", "witness": {"x": 1}, "tag": "kernel_proved"}\n'
        )
        tagged_result = micro_solver.solve_obligation(
            finite,
            repo_root=self.root,
            cycle=3,
            config=self.config,
            source_override=tagged,
        )
        self.assertIn("forbidden_assurance_tag", tagged_result["violations"])
        self.assertNotIn("kernel_proved", json.dumps(tagged_result))
        # Runtime parity mismatch: computes a wrong decisive outcome.
        parity_ob = self._bounded_obligation(
            lhs="1/2 + 1/3", rhs="4/5"
        )
        wrong = (
            'CONSTRAINTS = ["1/2 + 1/3 == 4/5"]\n'
            "def solve(payload):\n"
            "    assert isinstance(payload, dict)\n"
            '    if payload.get("lhs"):\n'
            '        return {"outcome": "proved", "witness": {"lhs": "5/6", "rhs": "4/5"}}\n'
            '    return {"outcome": "proved", "witness": {"lhs": "5/6", "rhs": "4/5"}}\n'
        )
        parity_result = micro_solver.solve_obligation(
            parity_ob,
            repo_root=self.root,
            cycle=4,
            config=self.config,
            source_override=wrong,
        )
        self.assertFalse(parity_result["ok"])
        self.assertEqual(parity_result["decision"], "quarantined")
        self.assertEqual(parity_result["reason"], "parity_mismatch")
        self.assertIn("parity_mismatch", parity_result["violations"])
        self.assertNotIn("kernel_proved", json.dumps(parity_result))
        summary = micro_solver.summary(self.root, config=self.config)
        self.assertGreaterEqual(summary["quarantined"], 4)
        self.assertGreaterEqual(summary["rejected"], 4)
        self.assertEqual(summary["promoted_baked"], 0)
        self.assertNotIn("kernel_proved", json.dumps(summary))
        state_text = (self.root / "state" / "baked_working_set.json").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("kernel_proved", state_text)

    def test_eviction_preserves_rollback_pointer_and_digest_only_cooldown(self) -> None:
        adapter_path = self.root / "state" / "adapter_trigger_state.json"
        adapter_path.write_text(
            json.dumps(
                {
                    "active_adapter": "lora",
                    "previous_known_good_adapter": "base",
                    "rollback_reason": None,
                }
            ),
            encoding="utf-8",
        )
        manager = micro_solver.MicroSolverManager(self.root, config=self.config)
        obligation = self._bounded_obligation()
        for cycle in (1, 2, 3):
            result = manager.run(obligation, cycle=cycle)
        self.assertTrue(result["promotion"]["promoted"])
        self.assertEqual(manager.summary()["promoted_baked"], 1)
        ticked = manager.tick(10)
        self.assertEqual(ticked["idle_evicted"], 1)
        summary = manager.summary()
        self.assertEqual(summary["promoted_baked"], 0)
        self.assertEqual(summary["cooldown_digest_count"], 1)
        pointer = summary["adapter_pointer"]
        self.assertEqual(pointer["active_adapter"], "lora")
        self.assertEqual(pointer["previous_known_good_adapter"], "base")
        self.assertIsNone(pointer["rollback_reason"])
        state_path = self.root / "state" / "baked_working_set.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["baked"], {})
        self.assertEqual(len(state["cooldown_digests"]), 1)
        cooldown_entry = next(iter(state["cooldown_digests"].values()))
        self.assertEqual(
            set(cooldown_entry),
            {"digest", "signature", "evicted_cycle", "expires_cycle", "reason"},
        )
        state_text = state_path.read_text(encoding="utf-8")
        self.assertNotIn("1/3 + 1/6", state_text)
        self.assertNotIn("def solve", state_text)
        blocked = manager.run(obligation, cycle=11)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["reason"], "cooldown_active")
        before_counts = manager.summary()
        self.assertEqual(before_counts["ephemeral_created"], 3)
        self.assertEqual(before_counts["ephemeral_destroyed"], 3)
        manager.tick(20)
        revived = manager.run(obligation, cycle=20)
        self.assertTrue(revived["ok"])
        self.assertTrue(revived["verified"])
        # Adapter rollback pointer stays authoritative and is not mutated by eviction.
        self.assertEqual(
            json.loads(adapter_path.read_text(encoding="utf-8"))["active_adapter"],
            "lora",
        )
        pipeline = tp.TrainingPipeline(self.root)
        rolled = pipeline.rollback_adapter("micro_solver_regression_test")
        self.assertEqual(rolled["state"]["active_adapter"], "base")
        refreshed = manager.summary()["adapter_pointer"]
        self.assertEqual(refreshed["active_adapter"], "base")
        self.assertEqual(refreshed["rollback_reason"], "micro_solver_regression_test")


class TestUnifiedFacadeAndSurgicalUpgrade(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        working_set._IN_PROCESS_REGISTRY.pop(str(self.root.resolve()), None)
        self.tmp.cleanup()

    def test_heavy_slots_and_maximal_bounded_k_runtime_caps(self) -> None:
        snap = solver_registry.snapshot()
        self.assertTrue(snap["metadata_valid"], snap["metadata_problems"])
        slots = {slot["slot"]: slot for slot in snap["heavy_solver_slots"]}
        self.assertEqual(slots["coqc"]["canonical_backend"], "coq")
        self.assertIn("rocq", slots["coqc"]["binaries"])
        self.assertEqual(slots["lean"]["canonical_backend"], "lean4")
        self.assertEqual(slots["isabelle"]["canonical_backend"], "isabelle")
        for simulator in ("ngspice", "iverilog", "verilator"):
            self.assertIn(simulator, slots)
            self.assertTrue(slots[simulator]["allowlisted"])
            self.assertFalse(slots[simulator]["ci_heavy_download_allowed"])
        self.assertEqual(solver_registry.resolve_backend_alias("rocq"), "coq")
        self.assertEqual(solver_registry.resolve_backend_alias("lean"), "lean4")

        time_capped = solver_factory.compute_bounded_dimensions(
            {"requested_k": 10**9},
            repo_root=self.root,
            runtime_caps={"wall_clock_timeout_seconds": 0.25},
            headroom={
                "free_disk_mb": 15000,
                "disk_usage_pct": 20,
                "inode_usage_pct": 1,
                "storage_pressure_warning": False,
            },
        )
        self.assertEqual(time_capped["max_bounded_k"], 500)
        self.assertEqual(time_capped["effective_k"], 500)
        self.assertTrue(time_capped["capped"])
        self.assertEqual(time_capped["ceiling_reason"], "compute_budget")
        self.assertFalse(time_capped["literal_infinite_axes"])

        rss_capped = solver_factory.compute_bounded_dimensions(
            {"requested_k": 5000},
            repo_root=self.root,
            runtime_caps={"wall_clock_timeout_seconds": 5.0, "rss_mb_peak_cap": 64.1},
            headroom={
                "free_disk_mb": 15000,
                "disk_usage_pct": 20,
                "inode_usage_pct": 1,
                "storage_pressure_warning": False,
            },
        )
        self.assertEqual(rss_capped["binding_cap"], "rss")
        self.assertLess(rss_capped["max_bounded_k"], 5000)
        self.assertEqual(rss_capped["ceiling_reason"], "memory_cap")
        self.assertEqual(rss_capped["effective_k"], rss_capped["max_bounded_k"])

        pressure_capped = solver_factory.compute_bounded_dimensions(
            {"requested_k": 10000},
            repo_root=self.root,
            headroom={
                "free_disk_mb": 20,
                "disk_usage_pct": 95,
                "inode_usage_pct": 95,
                "storage_pressure_warning": True,
            },
        )
        self.assertEqual(pressure_capped["max_bounded_k"], 100)
        self.assertEqual(pressure_capped["binding_cap"], "headroom")
        self.assertFalse(pressure_capped["headroom"]["disk_headroom_ok"])
        self.assertFalse(pressure_capped["headroom"]["inode_headroom_ok"])

        routed = solver_factory.route_obligation(
            {
                "backend": "rocq",
                "domain": "proof",
                "variant": "dependent_type_theory",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
            },
            repo_root=self.root,
            cycle=1,
            runtime_caps={"wall_clock_timeout_seconds": 1.0},
        )
        self.assertTrue(routed["ok"])
        self.assertTrue(routed["verified"])
        self.assertEqual(routed["outcome"], "proved")
        self.assertEqual(routed["heavy_slot"]["slot"], "coqc")
        self.assertIn("heavy_solver_slot_unavailable", routed["route"])
        self.assertIn("micro_solver_fallback", routed["route"])
        self.assertTrue(routed["micro_solver_fallback_used"])
        self.assertTrue(routed["micro_solver_bounded"])
        self.assertTrue(routed["constraint_retention_ok"])
        self.assertEqual(routed["unit_signature"], "dimensionless")
        self.assertIn("micro_solver_bounded", routed["assurance_tags"])
        self.assertNotIn("kernel_proved", json.dumps(routed))
        self.assertNotIn("100%_proved", json.dumps(routed))
        self.assertLessEqual(routed["bounded_dimensions"]["effective_k"], 2000)

    def test_facade_scoped_fields_and_spec_unit_ambiguity_vetoes(self) -> None:
        active = solver_factory.route_obligation(
            {
                "backend": "stdlib_exact",
                "domain": "arithmetic",
                "variant": "exact_fraction",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
            },
            repo_root=self.root,
            cycle=1,
        )
        self.assertTrue(active["ok"])
        self.assertEqual(active["route"], "active_backend")
        self.assertIn("logic_system", active)
        self.assertTrue(active["axioms"])
        self.assertEqual(active["unit_signature"], "dimensionless")
        self.assertTrue(active["constraint_retention_ok"])
        self.assertFalse(active["spec_drift"])
        self.assertFalse(active["translation_semantic_mismatch"])
        self.assertEqual(active["counterexample_regressions"], 0)

        def with_flag(flag: str, value: bool = True):
            return {
                "backend": "stdlib_exact",
                "domain": "arithmetic",
                "variant": "exact_fraction",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
                flag: value,
            }

        drift = solver_factory.route_obligation(with_flag("spec_drift"), repo_root=self.root, cycle=2)
        self.assertFalse(drift["verified"])
        self.assertEqual(drift["decision"], "vetoed")
        self.assertIn("spec_drift", drift["veto_reasons"])

        unit = solver_factory.route_obligation(with_flag("unit_mismatch"), repo_root=self.root, cycle=3)
        self.assertEqual(unit["decision"], "vetoed")
        self.assertIn("unit_mismatch", unit["veto_reasons"])

        ambiguous = solver_factory.route_obligation(with_flag("ambiguous"), repo_root=self.root, cycle=4)
        self.assertEqual(ambiguous["decision"], "vetoed")
        self.assertIn("ambiguity", ambiguous["veto_reasons"])

        parity = solver_factory.route_obligation(
            with_flag("translation_semantic_mismatch"), repo_root=self.root, cycle=5
        )
        self.assertEqual(parity["decision"], "vetoed")
        self.assertIn("translation_semantic_mismatch", parity["veto_reasons"])

        ce_reg = solver_factory.route_obligation(
            with_flag("counterexample_regressions", True), repo_root=self.root, cycle=6
        )
        self.assertEqual(ce_reg["decision"], "vetoed")
        self.assertIn("counterexample_regression", ce_reg["veto_reasons"])

        dropped = solver_factory.route_obligation(
            {
                "backend": "stdlib_exact",
                "domain": "arithmetic",
                "variant": "exact_fraction",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
                "constraints": ["1/3 + 1/6 == 1/2", "extra_constraint"],
            },
            repo_root=self.root,
            cycle=7,
            evaluators={
                "stdlib_exact": lambda _ob: {
                    "outcome": "proved",
                    "constraints": ["1/3 + 1/6 == 1/2"],
                }
            },
        )
        self.assertEqual(dropped["decision"], "vetoed")
        self.assertIn("dropped_constraints", dropped["veto_reasons"])
        self.assertEqual(dropped["dropped_constraints"], ["extra_constraint"])

    def test_surgical_self_and_solver_update_rollback(self) -> None:
        script_rel = ssu.TARGET_FILES["self"]
        target = self.root / script_rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(Path(script_rel).read_text(encoding="utf-8"), encoding="utf-8")
        protected = self.root / "verify_golden_suite.json"
        protected.write_text('{"frozen": true}', encoding="utf-8")
        holdout = self.root / "verify_holdout_suite.json"
        holdout.write_text('{"frozen": true}', encoding="utf-8")
        original = target.read_text(encoding="utf-8")

        bad = ssu.surgical_upgrade(
            self.root,
            target="self",
            trigger={"kind": "spec_drift", "reason": "test"},
            edit=lambda text: text + "\ndef broken(:\n",
        )
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["rolled_back"])
        self.assertEqual(bad["reason"], "schema_rejected")
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assertEqual(protected.read_text(encoding="utf-8"), '{"frozen": true}')

        marker = 'SELF_UPGRADE_MARKER: Dict[str, Any] = {"revision": 1, "last_trigger": None, "updated_at": None}'
        replacement = 'SELF_UPGRADE_MARKER: Dict[str, Any] = {"revision": 2, "last_trigger": "spec_drift", "updated_at": "test"}'

        def bump(text, _trigger):
            self.assertIn(marker, text)
            return text.replace(marker, replacement)

        vetoed = ssu.surgical_upgrade(
            self.root,
            target="self",
            trigger={"kind": "spec_drift", "reason": "test"},
            edit=bump,
            shadow_runner=lambda root, rel, commands: {
                "ok": False,
                "checks": {},
                "vetoes": ["shadow_failed:telos"],
            },
        )
        self.assertFalse(vetoed["ok"])
        self.assertTrue(vetoed["rolled_back"])
        self.assertEqual(vetoed["reason"], "shadow_veto")
        self.assertEqual(target.read_text(encoding="utf-8"), original)

        restored = ssu.surgical_upgrade(
            self.root,
            target="self",
            trigger={"kind": "spec_drift", "reason": "test"},
            edit=bump,
            shadow_runner=lambda root, rel, commands: {"ok": True, "checks": {}, "vetoes": []},
            post_apply_verifier=lambda root, key: {"ok": False, "vetoes": ["simulated_regression"]},
        )
        self.assertFalse(restored["ok"])
        self.assertTrue(restored["rolled_back"])
        self.assertEqual(restored["reason"], "post_apply_regression_rolled_back")
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        state = json.loads((self.root / "state" / "surgical_upgrade.json").read_text("utf-8"))
        self.assertEqual(state["history"][-1]["rollback_reason"], "post_apply_regression_rolled_back")

        solver_rel = ssu.TARGET_FILES["solver_factory"]
        solver_target = self.root / solver_rel
        solver_target.write_text(Path(solver_rel).read_text(encoding="utf-8"), encoding="utf-8")
        solver_original = solver_target.read_text(encoding="utf-8")
        solver_veto = ssu.surgical_upgrade(
            self.root,
            target="solver_factory",
            trigger={"kind": "unit_mismatch", "reason": "test"},
            shadow_runner=lambda root, rel, commands: {
                "ok": False,
                "checks": {},
                "vetoes": ["shadow_failed:counterexamples"],
            },
        )
        self.assertFalse(solver_veto["ok"])
        self.assertTrue(solver_veto["rolled_back"])
        self.assertEqual(solver_target.read_text(encoding="utf-8"), solver_original)

        solver_ok = ssu.surgical_upgrade(
            self.root,
            target="solver_factory",
            trigger={"kind": "unit_mismatch", "reason": "test"},
            shadow_runner=lambda root, rel, commands: {"ok": True, "checks": {}, "vetoes": []},
            post_apply_verifier=lambda root, key: True,
        )
        self.assertTrue(solver_ok["ok"])
        self.assertTrue(solver_ok["applied"])
        updated = solver_target.read_text(encoding="utf-8")
        self.assertIn("unit_mismatch", updated)
        self.assertTrue(solver_ok["hash_changed"])
        self.assertEqual(protected.read_text(encoding="utf-8"), '{"frozen": true}')
        self.assertEqual(holdout.read_text(encoding="utf-8"), '{"frozen": true}')

    def test_upgrade_requests_respect_allowlist_headroom_and_ci(self) -> None:
        gaps = self.root / "state" / "solver_gaps.json"
        gaps.write_text(
            json.dumps({"version": 1, "gaps": [{"key": "keep|me", "detections": 2}]}),
            encoding="utf-8",
        )
        healthy = {
            "free_disk_mb": 1000,
            "disk_usage_pct": 10,
            "inode_usage_pct": 1,
            "storage_pressure_warning": False,
            "quota_backoff_warning": False,
        }
        allowed = ssu.request_upgrade(
            self.root, backend="coqc", kind="demand", headroom=healthy, env={}
        )
        self.assertTrue(allowed["ok"])
        self.assertTrue(allowed["recorded"])
        payload = json.loads(gaps.read_text("utf-8"))
        self.assertEqual(payload["gaps"][0]["key"], "keep|me")
        self.assertEqual(payload["demand_requests"]["coqc|demand"]["count"], 1)
        self.assertTrue(payload["demand_requests"]["coqc|demand"]["headroom_ok"])

        again = ssu.request_upgrade(
            self.root,
            backend="coqc",
            kind="opportunistic_improvement",
            headroom=healthy,
            env={},
        )
        self.assertTrue(again["ok"])
        payload = json.loads(gaps.read_text("utf-8"))
        self.assertIn("coqc|opportunistic_improvement", payload["opportunistic_improvement_requests"])
        self.assertEqual(payload["demand_requests"]["coqc|demand"]["count"], 1)

        before_text = gaps.read_text("utf-8")
        denied_backend = ssu.request_upgrade(
            self.root, backend="not_allowlisted", kind="demand", headroom=healthy, env={}
        )
        self.assertFalse(denied_backend["ok"])
        self.assertIn("backend_not_allowlisted", denied_backend["rejection_reasons"])
        self.assertEqual(gaps.read_text("utf-8"), before_text)

        denied_headroom = ssu.request_upgrade(
            self.root,
            backend="coqc",
            kind="demand",
            headroom={**healthy, "storage_pressure_warning": True},
            env={},
        )
        self.assertFalse(denied_headroom["ok"])
        self.assertIn("storage_pressure_warning", denied_headroom["rejection_reasons"])
        self.assertEqual(gaps.read_text("utf-8"), before_text)

        denied_ci = ssu.request_upgrade(
            self.root,
            backend="coqc",
            kind="demand",
            headroom=healthy,
            env={"GITHUB_ACTIONS": "true"},
        )
        self.assertFalse(denied_ci["ok"])
        self.assertIn(
            "heavy_provisioning_outside_github_ci_required", denied_ci["rejection_reasons"]
        )
        self.assertEqual(gaps.read_text("utf-8"), before_text)
        state = json.loads((self.root / "state" / "surgical_upgrade.json").read_text("utf-8"))
        self.assertGreaterEqual(len(state["rejected_requests"]), 3)


class TestInsiderDefectRouterAndReportLinter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        (self.root / "scripts").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _copy_target(self, relative: str) -> Path:
        source = Path(__file__).resolve().parent.parent / relative
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
        return target

    def test_insider_defect_capture_and_canonical_deduplication(self) -> None:
        report = "\n".join(
            [
                "Result 100%_proved",
                "All gates passed",
                "2026-12-29T11:44:20+00:00 at shift window",
            ]
            + ["body line %d" % i for i in range(10)]
            + ["Warning caveat: physical_validation_required true"]
        )
        defects = idr.detect_report_defects(report, source="report")
        kinds = {item["kind"] for item in defects}
        self.assertIn("false_closure_header", kinds)
        self.assertIn("clock_shift_noise", kinds)
        self.assertIn("repeat_solved_item", kinds)
        self.assertIn("buried_caveat", kinds)
        router = idr.DefectRouter(self.root)
        first = router.observe([{"kind": "rss_creep", "detail": "rss rose 12.5 MB at 2026-12-29T11:00:00+00:00"}])
        self.assertEqual(first["captured_count"], 1)
        self.assertEqual(len(first["routed"]), 1)
        check_count = len(json.loads((self.root / idr.REGRESSIONS_RELATIVE).read_text("utf-8"))["checks"])
        self.assertEqual(check_count, 1)
        again = router.observe([{"kind": "rss_creep", "detail": "rss rose 18.9 MB at 2027-01-02T04:00:00+00:00"}])
        self.assertEqual(again["captured_count"], 0)
        self.assertEqual(again["duplicates_suppressed"], 1)
        self.assertEqual(len(json.loads((self.root / idr.REGRESSIONS_RELATIVE).read_text("utf-8"))["checks"]), 1)
        fingerprint = first["routed"][0]["fingerprint"]
        self.assertEqual(fingerprint, idr.canonical_fingerprint("rss_creep", "cycle_telemetry", "", "rss rose 99 MB at 2030-01-01T00:00:00+00:00"))
        router.mark_resolved(fingerprint)
        solved = router.observe([{"kind": "rss_creep", "detail": "rss rose 20 MB at 2028-03-04T05:00:00+00:00"}])
        self.assertEqual(len(solved["suppressed_repeats"]), 1)
        self.assertEqual(solved["routed_count"], 0)
        # Protected suites stay untouched; regression checks live in state only.
        self.assertTrue((self.root / idr.STATE_RELATIVE).is_file())
        self.assertFalse((self.root / "verify_golden_suite.json").exists())

    def test_anti_over_scrub_quarantine_preserves_caveats(self) -> None:
        text = "\n".join(
            [
                "All gates passed",
                "- solved item: old work",
                "2026-12-29T11:44:20+00:00 at shift window",
                "Solved warning: caveat bounded result not proven",
                "Caveat: physical_validation_required true",
                "Body detail",
            ]
        )
        result = report_linter.lint_report(text)
        self.assertIn("caveat bounded result not proven", result["cleaned_text"])
        self.assertIn("physical_validation_required", result["cleaned_text"])
        self.assertNotIn("All gates passed", result["cleaned_text"])
        self.assertNotIn("solved item: old work", result["cleaned_text"])
        self.assertNotIn("shift window", result["cleaned_text"])
        self.assertGreaterEqual(result["quarantined_count"], 1)
        filtered = report_linter.filter_open_items(
            [
                "already solved: old work",
                "blocker: physical_validation_required hardware test",
                "2026-12-29T11:44:20+00:00 at shift window",
            ]
        )
        self.assertEqual(filtered["removed_count"], 2)
        self.assertEqual(filtered["quarantined_count"], 1)
        self.assertIn("physical_validation_required", str(filtered["kept"]))
        router = idr.DefectRouter(self.root)
        result = router.observe(
            [
                {
                    "kind": "buried_caveat",
                    "detail": "warning caveat buried below header",
                    "preserve_text": "Warning: bounded result",
                }
            ]
        )
        self.assertEqual(result["quarantined_count"], 1)
        self.assertEqual(result["routed_count"], 0)
        self.assertEqual(result["summary"]["quarantine_count"], 1)
        self.assertIn("Warning: bounded result", json.dumps(router.summary()["open"]) + json.dumps(result["quarantined"]))

    def test_live_surgical_target_and_self_rule_patch_with_rollback(self) -> None:
        stub = lambda *_args, **_kwargs: {"ok": True, "checks": {}, "vetoes": []}
        router_target = self._copy_target("insider_defect_router.py")
        before = router_target.read_text("utf-8")
        applied = ssu.surgical_upgrade(
            self.root,
            target="insider_defect_router",
            trigger={"kind": "spec_drift", "reason": "router_self_rule_test"},
            triggers=[{"kind": "spec_drift", "reason": "router_self_rule_test"}],
            shadow_runner=stub,
            post_apply_verifier=lambda *_args: True,
        )
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(applied["applied"])
        after = router_target.read_text("utf-8")
        self.assertIn('"last_trigger": "spec_drift"', after)
        self.assertNotEqual(before, after)
        rules_after = json.loads(after.split("ROUTER_RULES: Dict[str, Any] = ", 1)[1].splitlines()[0])
        self.assertEqual(rules_after["revision"], 2)
        self.assertIn("spec_drift", rules_after)

        ssu_target = self._copy_target("scripts/surgical_solver_upgrade.py")
        self_edit = ssu.surgical_upgrade(
            self.root,
            target="self",
            trigger={"kind": "rss_creep", "reason": "self_rule_test"},
            triggers=[{"kind": "rss_creep", "reason": "self_rule_test"}],
            shadow_runner=stub,
            post_apply_verifier=lambda *_args: True,
        )
        self.assertTrue(self_edit["ok"], self_edit)
        self.assertIn('"last_trigger": "rss_creep"', ssu_target.read_text("utf-8"))

        linter_target = self._copy_target("report_linter.py")
        original_bytes = linter_target.read_bytes()
        rolled = ssu.surgical_upgrade(
            self.root,
            target="report_linter",
            trigger={"kind": "false_closure_header", "reason": "rollback_test"},
            triggers=[{"kind": "false_closure_header", "reason": "rollback_test"}],
            shadow_runner=stub,
            post_apply_verifier=lambda *_args: False,
        )
        self.assertFalse(rolled["ok"])
        self.assertTrue(rolled["rolled_back"])
        self.assertEqual(rolled["reason"], "post_apply_regression_rolled_back")
        self.assertEqual(linter_target.read_bytes(), original_bytes)

    def test_requires_real_human_task_routing(self) -> None:
        router = idr.DefectRouter(self.root)
        result = router.observe(
            [
                {"kind": "physical_validation", "detail": "hardware assembly must be tested", "physical_validation_required": True},
                {"kind": "unit_mismatch", "detail": "gap length|unit_check: incompatible units", "key": "length|unit_check"},
            ]
        )
        self.assertEqual(result["human_task_count"], 1)
        self.assertEqual(result["human_tasks"][0]["classification"], "requires_real_human_task")
        self.assertIn("Physically", result["human_tasks"][0]["action"])
        self.assertEqual(result["routed_count"], 1)
        self.assertEqual(result["routed"][0]["kind"], "unit_mismatch")
        self.assertFalse(any(item.get("kind") == "physical_validation" for item in result["routed"]))

    def test_rss_creep_detection_and_bounded_memory_invariants(self) -> None:
        records = []
        for index in range(6):
            records.append(
                {
                    "record_type": "engineer_cycle",
                    "rss_mb_peak": 200.0 + index * 10.0,
                    "steps": [{"module": "prover", "phase": "prove", "rss_delta_mb": 4.0}],
                }
            )
        creep = idr.detect_rss_creep(records)
        self.assertIsNotNone(creep)
        self.assertEqual(creep["kind"], "rss_creep")
        self.assertEqual(creep["driver"], "prover")
        dropped = idr.detect_state_defects(
            self.root,
            telemetry_records=[{"constraint_retention_ok": False, "dropped_constraints": ["x>0"]}],
        )
        self.assertIn("dropped_constraint", {item["kind"] for item in dropped})
        ledger = self.root / "ledger.jsonl"
        ledger.write_text("\n".join(json.dumps({"n": i}) for i in range(10)) + "\n", encoding="utf-8")
        compacted = ct.compact_ledger_bounded(ledger, max_lines=4)
        self.assertTrue(compacted["ok"])
        self.assertTrue(compacted["compacted"])
        self.assertEqual(compacted["after_lines"], 4)
        self.assertTrue(ledger.is_file())
        kept = [json.loads(line) for line in ledger.read_text("utf-8").splitlines()]
        self.assertEqual([item["n"] for item in kept], [6, 7, 8, 9])
        inv = ct.ledger_invariants(ledger)
        self.assertTrue(inv["ok"])
        self.assertEqual(inv["lines"], 4)
        self.assertGreaterEqual(ct.MEMORY_INVARIANTS["max_ledger_lines"], 100)
        self.assertIn("max_steps_per_record", ct.MEMORY_INVARIANTS)
        self.assertEqual(ct.MEMORY_INVARIANTS["max_ledger_lines"], 20000)
        self.assertTrue(ct.compact_ledger_bounded(ledger, max_lines=20000)["ok"])
        rss_ok = ct.rss_regression_check(
            [
                {
                    "rss_mb_peak": 260.0,
                    "steps": [{"module": "prover", "rss_delta_mb": 60.0}],
                }
            ]
        )
        self.assertTrue(rss_ok["ok"])
        self.assertEqual(rss_ok["driver"], "prover")
        rss_unattributed = ct.rss_regression_check([{"rss_mb_peak": 260.0}])
        self.assertFalse(rss_unattributed["ok"])
        self.assertEqual(rss_unattributed["reason"], "regression_without_attribution")
        non_solver_records = [
            {"record_type": "fence_cache_hit"},
            {"record_type": "fence_audit"},
            {"record_type": "recovery_gap"},
            {"record_type": "unit_check_probe", "rss_mb_peak": 198.0},
        ]
        inv = ct.memory_and_signal_invariants(
            self.root, ledger_path=ledger, telemetry_records=non_solver_records
        )
        self.assertTrue(inv["signal"]["ok"])
        self.assertEqual(inv["signal"]["non_solver_in_organic_count"], 0)
        self.assertTrue(inv["rss"]["ok"])

    def test_organic_signal_excludes_nonsolver_telemetry_noise(self) -> None:
        rows = [
            {"record_type": "fence_cache_hit", "signature_hash": "sig-%d" % i, "ts": "2026-12-29T00:00:%02d+00:00" % (i % 60)}
            for i in range(20)
        ]
        rows.extend(
            [
                {"record_type": "unit_check_probe", "id": "u1", "outcome": "proved", "lhs": "1 m", "rhs": "1 m"},
                {"record_type": "unit_check_probe", "id": "u2", "outcome": "disproved_with_counterexample", "lhs": "1 m", "rhs": "1 s"},
            ]
        )
        _write_jsonl(self.root / "cycle_telemetry.jsonl", rows)
        summary = dh.Harvester(self.root, signal_window=10).harvest()
        self.assertEqual(summary["by_origin"].get("telemetry"), 20)
        self.assertEqual(summary["by_origin"].get("organic"), 2)
        self.assertEqual(summary["organic_signal_rate_window"], 1.0)
        self.assertFalse(summary["organic_signal_starvation_warning"])
        # A stale noisy stored window is rebuilt from clean shard records.
        index_path = self.root / "data" / "harvested" / "index.json"
        index = json.loads(index_path.read_text("utf-8"))
        index["organic_outcome_window"] = ["unknown_undecidable"] * 10
        index["organic_signal_monitor"] = {
            "signal_starvation_warning": True,
            "signal_rate": 0.0,
            "signal_samples": 0,
            "abstention_ratio": 1.0,
            "sample_count": 10,
            "priority_task_families": ["rational_identity"],
        }
        index_path.write_text(json.dumps(index), encoding="utf-8")
        _write_jsonl(
            self.root / "data" / "traces" / "fresh_unit.jsonl",
            [{"record_type": "unit_check_probe", "id": "u3", "outcome": "proved", "lhs": "2 m", "rhs": "2 m"}],
        )
        refreshed = dh.Harvester(self.root, signal_window=10).harvest()
        self.assertFalse(refreshed["organic_signal_starvation_warning"])
        self.assertGreater(refreshed["organic_signal_rate_window"], 0.9)

    def test_organic_starvation_drain_routes_real_verified_signals(self) -> None:
        index_path = self.root / "data" / "harvested" / "index.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "organic_outcome_window": ["unknown_undecidable"] * 10,
                    "organic_signal_monitor": {
                        "signal_starvation_warning": True,
                        "signal_rate": 0.0,
                        "signal_samples": 0,
                        "abstention_ratio": 1.0,
                        "sample_count": 10,
                        "priority_task_families": ["rational_identity", "algebra_sample"],
                    },
                }
            ),
            encoding="utf-8",
        )
        result = bs.drain_organic_signal(self.root, max_tasks=3, cycle=7)
        self.assertTrue(result["ran"], result)
        self.assertGreaterEqual(result["evaluated_count"], 1)
        self.assertTrue(all(item["verified"] for item in result["evaluated"]))
        self.assertTrue(
            all(
                item["outcome"] in ("proved", "disproved_with_counterexample")
                for item in result["evaluated"]
            )
        )
        self.assertFalse(result["organic_signal_starvation_warning"])
        trace = self.root / "data" / "traces" / "organic_drain.jsonl"
        self.assertTrue(trace.is_file())
        rows = [json.loads(line) for line in trace.read_text("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row["signal_origin"] == "organic" for row in rows))
        second = bs.drain_organic_signal(self.root, max_tasks=3, cycle=8)
        self.assertFalse(second["ran"])

    def test_all_eight_capability_routes_and_honest_heavy_fallback(self) -> None:
        expected = {
            "boolean|cnf_sat": "python-sat",
            "logic|cnf_sat": "python-sat",
            "constraint|cp_sat": "ortools",
            "constraint|integer_linear": "ortools",
            "optimization|cp_sat": "ortools",
            "optimization|integer_linear": "ortools",
            "proof|dependent_type_theory": "coq",
            "proof|higher_order_logic": "isabelle",
        }
        snap = solver_registry.snapshot()
        routes = {r["key"]: r for r in snap["obligation_capability_routes"]}
        self.assertEqual(set(routes), set(expected))
        for key, backend in expected.items():
            self.assertEqual(routes[key]["backend"], backend)
            self.assertTrue(routes[key]["capability_wired"])
            self.assertTrue(routes[key]["fallback_route"])
            self.assertFalse(routes[key]["available"])
        for key in (
            "proof|dependent_type_theory",
            "proof|higher_order_logic",
        ):
            route = routes[key]
            self.assertTrue(route["unprovisioned_heavy_slot"])
            self.assertEqual(
                route["fallback_route"],
                "unprovisioned_heavy_slot_bounded_micro_solver",
            )
            self.assertEqual(route["boundary_status"], "unprovisioned_heavy_slot")
            self.assertFalse(route["external_prover_provisioned"])
        for key, backend in expected.items():
            domain, variant = key.split("|", 1)
            routed = solver_factory.route_obligation(
                {
                    "domain": domain,
                    "variant": variant,
                    "kind": "rational_identity",
                    "lhs": "1/3 + 1/6",
                    "rhs": "1/2",
                },
                repo_root=self.root,
                cycle=1,
                runtime_caps={"wall_clock_timeout_seconds": 1.0},
                headroom={
                    "free_disk_mb": 15000,
                    "disk_usage_pct": 20,
                    "inode_usage_pct": 1,
                    "storage_pressure_warning": False,
                },
            )
            self.assertEqual(routed["capability_key"], key)
            self.assertEqual(routed["backend"], backend)
            self.assertTrue(routed["ok"], routed)
            self.assertTrue(routed["verified"], routed)
            self.assertEqual(routed["outcome"], "proved")
            self.assertEqual(routed["boundary_status"], "bounded_verified")
            self.assertTrue(routed["micro_solver_fallback_used"])
            self.assertTrue(routed["missing_backend"])
            self.assertFalse(routed["backend_available"])
            self.assertTrue(routed["fallback_route"])
            self.assertNotIn("+micro_solver_fallback+micro_solver_fallback", routed["route"])
            if key.startswith("proof|"):
                self.assertTrue(routed["unprovisioned_heavy_slot"])
                self.assertFalse(routed["external_prover_provisioned"])
                self.assertIn("heavy_solver_slot_unavailable", routed["route"])
                self.assertIn("micro_solver_fallback", routed["route"])
            serialized = json.dumps(routed)
            for forbidden in (
                "100%_proved",
                "kernel_proved",
                "physically_proven_without_testing",
            ):
                self.assertNotIn(forbidden, serialized)

    def test_router_reconciles_resolved_and_fallback_routed_gaps(self) -> None:
        gaps = []
        for key, reason in (
            ("boolean|cnf_sat", "optional_package_missing:python-sat"),
            ("logic|cnf_sat", "optional_package_missing:python-sat"),
            ("constraint|cp_sat", "optional_package_missing:ortools"),
            ("constraint|integer_linear", "optional_package_missing:ortools"),
            ("optimization|cp_sat", "optional_package_missing:ortools"),
            ("optimization|integer_linear", "optional_package_missing:ortools"),
        ):
            domain, variant = key.split("|", 1)
            backend = "python-sat" if domain in ("boolean", "logic") else "ortools"
            gaps.append(
                {
                    "key": key,
                    "domain": domain,
                    "variant": variant,
                    "backend": backend,
                    "reason": reason,
                    "resolved": True,
                    "resolved_reason": "demand_triggered_optional_install",
                    "parity_check_passed": True,
                }
            )
        for key, backend, tool in (
            ("proof|dependent_type_theory", "coq", "coqc"),
            ("proof|higher_order_logic", "isabelle", "isabelle"),
        ):
            domain, variant = key.split("|", 1)
            gaps.append(
                {
                    "key": key,
                    "domain": domain,
                    "variant": variant,
                    "backend": backend,
                    "reason": f"external_toolchain_missing:{tool}",
                }
            )
        gaps.append(
            {
                "key": "dimensional_analysis|unit_check",
                "domain": "dimensional_analysis",
                "variant": "unit_check",
                "backend": "pint",
                "reason": "optional_package_missing:pint",
            }
        )
        gaps.append(
            {
                "key": "proof|spec_drift",
                "domain": "proof",
                "variant": "spec_drift",
                "backend": "coq",
                "reason": "spec_drift_detected",
            }
        )
        gaps_path = self.root / "state" / "solver_gaps.json"
        gaps_path.write_text(
            json.dumps({"version": 1, "gaps": gaps}, indent=2), encoding="utf-8"
        )
        with mock.patch.object(
            solver_registry, "get_backend", return_value={"name": "pint", "available": False}
        ):
            detected = idr.detect_state_defects(self.root, telemetry_records=[])
        kinds = {item["kind"] for item in detected}
        self.assertIn("spec_drift", kinds)
        missing = [item for item in detected if item["kind"] == "missing_backend"]
        capability_keys = {
            "boolean|cnf_sat",
            "logic|cnf_sat",
            "constraint|cp_sat",
            "constraint|integer_linear",
            "optimization|cp_sat",
            "optimization|integer_linear",
            "proof|dependent_type_theory",
            "proof|higher_order_logic",
        }
        self.assertFalse(
            any(item.get("key") in capability_keys for item in missing), missing
        )
        # An unrelated missing package is still reported, not silently absorbed.
        self.assertEqual(
            [item.get("key") for item in missing],
            ["dimensional_analysis|unit_check"],
        )
        snap = {
            "backends": [
                {
                    "name": "pint",
                    "domain": ["dimensional_analysis"],
                    "variant": ["unit_check"],
                    "available": False,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "pint"},
                }
            ]
        }
        reconciled = solver_factory.reconcile_gaps(
            self.root, registry_snapshot=snap
        )
        self.assertIn("proof|dependent_type_theory", reconciled["routed_fallback_gaps"])
        self.assertIn("proof|higher_order_logic", reconciled["routed_fallback_gaps"])
        saved = json.loads(gaps_path.read_text("utf-8"))
        by_key = {g["key"]: g for g in saved["gaps"]}
        for key in ("proof|dependent_type_theory", "proof|higher_order_logic"):
            self.assertTrue(by_key[key]["routed_fallback"])
            self.assertTrue(by_key[key]["capability_wired"])
            self.assertEqual(by_key[key]["route_status"], "routed_fallback")
            self.assertTrue(by_key[key]["unprovisioned_heavy_slot"])
            self.assertFalse(by_key[key]["external_prover_provisioned"])
            self.assertFalse(by_key[key].get("resolved", False))
        for key in (
            "boolean|cnf_sat",
            "logic|cnf_sat",
            "constraint|cp_sat",
            "constraint|integer_linear",
            "optimization|cp_sat",
            "optimization|integer_linear",
        ):
            self.assertTrue(by_key[key]["resolved"])
            self.assertTrue(by_key[key]["capability_wired"])

        # Legacy open router entries for all 8 keys clear on reconcile.
        router = idr.DefectRouter(self.root)
        legacy = []
        for key in (
            "boolean|cnf_sat",
            "logic|cnf_sat",
            "constraint|cp_sat",
            "constraint|integer_linear",
            "optimization|cp_sat",
            "optimization|integer_linear",
            "proof|dependent_type_theory",
            "proof|higher_order_logic",
        ):
            legacy.append(
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "key": key,
                    "detail": f"gap {key}: capability route",
                }
            )
        observed = router.observe(legacy)
        self.assertEqual(observed["summary"]["open_count"], 8)
        cleared = router.reconcile_closed(self.root, [])
        self.assertEqual(cleared["closed_count"], 8)
        self.assertEqual(router.summary()["open_count"], 0)
        resolved = json.loads(
            (self.root / idr.STATE_RELATIVE).read_text("utf-8")
        )["resolved"]
        self.assertTrue(
            all(
                item.get("resolved_reason")
                == "routed_via_declared_capability_or_fallback"
                for item in resolved
            )
        )

    def test_quarantine_audit_and_non_suppression_of_genuine_caveats(self) -> None:
        audit = idr.audit_quarantine()
        self.assertTrue(audit["ok"], audit)
        self.assertGreater(audit["lint_quarantined_count"], 0)
        self.assertGreater(audit["router_quarantined_count"], 0)
        self.assertEqual(audit["report_misclassified_missing_backend"], 0)
        self.assertEqual(audit["router_routed_missing_backend"], 0)
        self.assertTrue(audit["preserved_in_cleaned_text"])
        router = idr.DefectRouter(self.root)
        observed = router.observe(
            [
                {
                    "kind": "caveat",
                    "detail": "missing_backend coqc caveat: unverified anomaly kept",
                    "preserve_text": "caveat: unverified anomaly kept",
                    "severity": "warning",
                },
                {
                    "kind": "warning",
                    "detail": "genuine warning: bounded fallback not proven; missing_backend metadata",
                    "preserve_text": "genuine warning: bounded fallback not proven",
                },
            ]
        )
        self.assertEqual(observed["quarantined_count"], 2)
        self.assertEqual(observed["routed_count"], 0)
        self.assertEqual(observed["summary"]["quarantine_count"], 2)
        self.assertFalse(
            any(item.get("kind") == "missing_backend" for item in observed["routed"])
        )
        # Quarantined caveats are preserved verbatim in state, never scrubbed.
        state_text = (self.root / idr.STATE_RELATIVE).read_text("utf-8")
        self.assertIn("unverified anomaly kept", state_text)
        self.assertIn("bounded fallback not proven", state_text)

    def test_anti_masking_reconciliation_guard(self) -> None:
        gaps = [
            {
                "key": "dimensional_analysis|unit_check",
                "domain": "dimensional_analysis",
                "variant": "unit_check",
                "backend": "pint",
                "reason": "optional_package_missing:pint",
                "resolved": True,
                "resolved_reason": "optional_package_available",
            },
            {
                "key": "proof|dependent_type_theory",
                "domain": "proof",
                "variant": "dependent_type_theory",
                "backend": "coq",
                "reason": "external_toolchain_missing:coqc",
                "routed_fallback": True,
                "unprovisioned_heavy_slot": True,
                "external_prover_provisioned": False,
                "boundary_status": "missing_backend",
                "capability_wired": True,
                "fallback_route": "unprovisioned_heavy_slot_bounded_micro_solver",
            },
            {
                "key": "proof|higher_order_logic",
                "domain": "proof",
                "variant": "higher_order_logic",
                "backend": "isabelle",
                "reason": "external_toolchain_missing:isabelle",
                "routed_fallback": True,
                "unprovisioned_heavy_slot": True,
                "capability_wired": True,
                "fallback_route": "unprovisioned_heavy_slot_bounded_micro_solver",
            },
        ]
        gaps_path = self.root / "state" / "solver_gaps.json"
        gaps_path.write_text(
            json.dumps({"version": 1, "gaps": gaps}, indent=2), encoding="utf-8"
        )
        router = idr.DefectRouter(self.root)
        router.observe(
            [
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "key": "dimensional_analysis|unit_check",
                    "detail": "gap dimensional_analysis|unit_check: optional_package_missing:pint",
                },
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "key": "proof|dependent_type_theory",
                    "detail": "gap proof|dependent_type_theory: external_toolchain_missing:coqc",
                },
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "key": "proof|higher_order_logic",
                    "detail": "gap proof|higher_order_logic: external_toolchain_missing:isabelle",
                },
            ]
        )
        with mock.patch.object(solver_registry, "runtime_probe", return_value=False):
            cleared = router.reconcile_closed(self.root, [])
        # Unverified resolved flag and incomplete heavy metadata must not vanish.
        self.assertEqual(cleared["closed_count"], 1)
        self.assertEqual(cleared["blocked_count"], 2)
        reasons = {item["key"]: item["blocked_reason"] for item in cleared["blocked_closures"]}
        self.assertEqual(
            reasons.get("dimensional_analysis|unit_check"),
            "resolved_without_runtime_or_parity_verification",
        )
        self.assertEqual(
            reasons.get("proof|higher_order_logic"),
            "routed_fallback_missing_boundary_metadata",
        )
        self.assertEqual(router.summary()["open_count"], 2)

        # Passing parity evidence closes the optional gap; complete heavy metadata closes.
        gaps[0]["parity_check_passed"] = True
        gaps_path.write_text(
            json.dumps({"version": 1, "gaps": gaps}, indent=2), encoding="utf-8"
        )
        router2 = idr.DefectRouter(self.root)
        router2.observe(
            [
                {
                    "kind": "missing_backend",
                    "target": "solver_factory",
                    "key": "dimensional_analysis|unit_check",
                    "detail": "gap dimensional_analysis|unit_check: optional_package_missing:pint",
                }
            ]
        )
        with mock.patch.object(solver_registry, "runtime_probe", return_value=False):
            verified = router2.reconcile_closed(self.root, [])
        self.assertEqual(verified["closed_count"], 1)

        # reconcile_gaps refuses to mark a gap resolved when the claim fails probe.
        probe_gap = {
            "key": "logic|cnf_sat",
            "domain": "logic",
            "variant": "cnf_sat",
            "backend": "python-sat",
            "reason": "optional_package_missing:python-sat",
            "deferred": True,
        }
        gaps_path.write_text(
            json.dumps({"version": 1, "gaps": [probe_gap]}, indent=2), encoding="utf-8"
        )
        snap = {
            "backends": [
                {
                    "name": "python-sat",
                    "domain": ["logic", "boolean"],
                    "variant": ["cnf_sat"],
                    "available": True,
                    "gate_eligible": True,
                    "maturity_tier": "stable",
                    "probe": {"kind": "module", "value": "pysat"},
                }
            ]
        }
        with mock.patch.object(solver_registry, "runtime_probe", return_value=False):
            blocked = solver_factory.reconcile_gaps(self.root, registry_snapshot=snap)
        self.assertEqual(blocked["changed"], 0)
        self.assertEqual(
            [item["key"] for item in blocked["blocked_closures"]], ["logic|cnf_sat"]
        )
        saved = json.loads(gaps_path.read_text("utf-8"))["gaps"][0]
        self.assertFalse(saved.get("resolved", False))
        self.assertEqual(
            saved.get("closure_blocked_reason"), "backend_availability_not_verified"
        )

    def test_live_stream_quarantine_parity(self) -> None:
        live = idr.audit_live_quarantine()
        self.assertTrue(live["ok"], live)
        self.assertEqual(live["dropped_count"], 0)
        self.assertEqual(live["report_misclassified_missing_backend"], 0)
        self.assertEqual(live["router_routed_missing_backend"], 0)
        self.assertGreater(live["router_quarantined_count"], 0)
        self.assertGreater(live["router_open_count"], 0)
        self.assertTrue(live["preserved_in_cleaned_text"])

        _write_jsonl(
            self.root / "cycle_telemetry.jsonl",
            [
                {
                    "record_type": "engineer_cycle",
                    "cycle": 9,
                    "spec_drift": "captured live drift",
                    "translation_semantic_mismatch": "captured live mismatch",
                    "unit_mismatch": "captured unit warning",
                }
            ],
        )
        with_real = idr.audit_live_quarantine(repo_root=self.root)
        self.assertTrue(with_real["ok"], with_real)
        self.assertEqual(with_real["real_records_checked"], 1)

        # Simulated over-scrub: protected line dropped from output and router state.
        text = "\n".join(
            [
                "All gates passed",
                "Warning caveat: bounded result not proven for coqc",
            ]
        )
        fake_lint = {
            "cleaned_text": "All gates passed",
            "quarantined": [],
        }
        violations = report_linter.quarantine_parity_violations(
            text,
            lint_result=fake_lint,
            router_quarantine=[],
            router_open=[],
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("dropped_from_output_quarantine_and_open", violations[0]["reason"])

    def test_requires_real_human_task_external_wall_classification(self) -> None:
        external_cases = [
            {"kind": "secret_provisioning", "detail": "missing API secret in environment"},
            {"kind": "billing", "detail": "provider quota lockout exceeded rate limit 429"},
            {"kind": "hardware", "detail": "physical hardware assembly required"},
            {"kind": "legal_policy", "detail": "policy decision approval required"},
            {
                "kind": "missing_backend",
                "detail": "coqc external_prover provisioning requested outside runner limits",
            },
        ]
        for case in external_cases:
            info = idr.classify_human_task(case)
            self.assertIsNotNone(info, case)
            self.assertEqual(info["classification"], "requires_real_human_task")
            self.assertTrue(info["action"])
        autonomous_cases = [
            {"kind": "unit_mismatch", "detail": "gap length|unit_check: incompatible units"},
            {"kind": "spec_drift", "detail": "solver_factory drift detected"},
            {"kind": "translation_semantic_mismatch", "detail": "meaning changed"},
            {"kind": "rss_creep", "detail": "rss rose 20 MB over 5 cycles"},
            {
                "kind": "missing_backend",
                "detail": "coq missing but bounded fallback available",
                "routed_fallback": True,
            },
        ]
        for case in autonomous_cases:
            self.assertIsNone(idr.classify_human_task(case), case)
        router = idr.DefectRouter(self.root)
        result = router.observe(external_cases[:2])
        self.assertEqual(result["human_task_count"], 2)
        self.assertEqual(result["routed_count"], 0)

    def test_rollback_circuit_breaker_trips_after_repeated_failures(self) -> None:
        self._copy_target("report_linter.py")
        veto_stub = lambda *_args, **_kwargs: {
            "ok": False,
            "checks": {},
            "vetoes": ["shadow_failed:verify"],
        }
        router = idr.DefectRouter(self.root, surgical_runner=veto_stub)
        defect = {
            "kind": "false_closure_header",
            "target": "report_linter",
            "key": "false_closure",
            "detail": "forbidden closure tag present: 100%_proved",
        }
        first = router.observe([defect], apply_surgical=True)
        self.assertEqual(first["routed_count"], 1)
        self.assertEqual(first["quarantined_count"], 0)
        second = router.observe([defect], apply_surgical=True)
        self.assertEqual(second["quarantined_count"], 0)
        third = router.observe([defect], apply_surgical=True)
        self.assertEqual(third["quarantined_count"], 1)
        quarantine_entry = third["quarantined"][0]
        self.assertEqual(quarantine_entry["reason"], "rollback_circuit_breaker_tripped")
        self.assertEqual(quarantine_entry["rollback_reason"], "shadow_veto")
        self.assertEqual(quarantine_entry["attempts"], 3)
        summary = router.summary()
        self.assertEqual(summary["open_count"], 0)
        self.assertEqual(summary["quarantine_count"], 1)
        self.assertTrue(
            any(
                item.get("quarantine_reason") == "rollback_circuit_breaker_tripped"
                and item.get("rollback_reason") == "shadow_veto"
                for item in json.loads(
                    (self.root / idr.STATE_RELATIVE).read_text("utf-8")
                )["quarantine"]
            )
        )
        breaker = ssu.rollback_circuit_breaker(
            self.root, fingerprint=quarantine_entry["fingerprint"]
        )
        self.assertTrue(breaker["tripped"])
        self.assertEqual(breaker["consecutive_rollbacks"], 3)
        self.assertEqual(breaker["last_rollback_reason"], "shadow_veto")
        fourth = router.observe([defect], apply_surgical=True)
        self.assertEqual(fourth["quarantined_count"], 0)
        self.assertGreaterEqual(fourth["duplicates_suppressed"], 1)



class TestFrontierPeakCompilerForwarder(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_multi_axis_discovery_cross_connections_and_pruning(self) -> None:
        registry = fa.FrontierAxisRegistry(self.root)
        snap = registry.snapshot()
        required = {
            "mathematics",
            "physics",
            "theoretical_frameworks",
            "materials_science",
            "chemistry",
            "biology",
            "imagination",
            "cognition_semantics",
            "meta_theories",
            "paradoxes",
            "algorithms",
            "systems_architecture",
            "wishing",
        }
        self.assertTrue(required.issubset(set(snap["domains"])))
        self.assertGreaterEqual(snap["domain_count"], len(required))
        self.assertGreaterEqual(snap["axis_count"], 40)
        discovered = registry.discover(["domain: neurology", "new domain astrobiology"])
        names = {d["domain"] for d in discovered}
        self.assertIn("neurology", names)
        self.assertIn("astrobiology", names)
        self.assertIn("neurology", registry.snapshot()["auto_discovered_domains"])
        hypotheses = registry.hypotheses(limit=100)
        self.assertGreater(len(hypotheses), 0)
        self.assertTrue(all(h["boundary_status"] == "hypothesis" for h in hypotheses))
        self.assertTrue(any(h["physical_validation_required"] for h in hypotheses))
        connections = registry.cross_connect(limit=50)
        self.assertGreater(len(connections), 0)
        conn = connections[0]
        for key in ("source_domain", "target_domain", "shared_motifs", "analogy", "confidence"):
            self.assertIn(key, conn)
        self.assertTrue(conn["shared_motifs"])
        candidates = [
            {"id": "h1", "domain": "physics", "axis": "symmetry", "prompt": "same idea", "score": 0.9},
            {"id": "h2", "domain": "physics", "axis": "symmetry", "prompt": "same idea", "score": 0.8},
            {"id": "h3", "domain": "physics", "axis": "limit", "prompt": "loop", "score": 0.9, "depends_on": ["h3"]},
            {"id": "h4", "domain": "physics", "axis": "noise", "prompt": "weak", "score": 0.05},
            {"id": "h5", "domain": "physics", "axis": "duality", "prompt": "strong", "score": 0.85},
        ]
        pruned = registry.prune(candidates, min_score=0.2)
        reasons = {p["id"]: p["reason"] for p in pruned["pruned"]}
        self.assertEqual(reasons["h2"], "redundant_duplicate")
        self.assertEqual(reasons["h3"], "circular_dependency")
        self.assertEqual(reasons["h4"], "low_yield_below_threshold")
        self.assertEqual({i["id"] for i in pruned["kept"]}, {"h1", "h5"})
        self.assertEqual(pruned["audit"]["policy"], "additive_prune_quarantine_only_no_deletion")
        expansion = fa.run_frontier_expansion(self.root, texts=["domain: mycology"], dry_run=True)
        self.assertTrue(expansion["ok"])
        self.assertIn("mycology", expansion["auto_discovered_domains"])
        self.assertGreater(expansion["connection_count"], 0)
        self.assertFalse((self.root / fa.AUDIT_RELATIVE).exists())
        self.assertIn("frontier_axes", solver_registry.snapshot())
        self.assertGreaterEqual(telos_module.frontier_axis_snapshot(self.root)["domain_count"], 13)

    def test_cross_formalism_translation_vetoes(self) -> None:
        bad = solver_factory.translate_obligation(
            {"constraints": ["x + 1 == 2"]}, "sympy", "python-sat"
        )
        self.assertFalse(bad["ok"])
        self.assertFalse(bad["constraint_retention_ok"])
        self.assertTrue(bad["translation_semantic_mismatch"])
        self.assertIn("translation_semantic_mismatch", bad["vetoes"])
        self.assertIn("dropped_constraints", bad["vetoes"])
        self.assertEqual(bad["dropped_constraints"], ["x + 1 == 2"])
        self.assertEqual(bad["boundary_status"], "vetoed")
        good = solver_factory.translate_obligation(
            {"constraints": ["x + 1 == 2"], "unit_signature": "kg|m", "physical_validation_required": True},
            "sympy",
            "sympy",
        )
        self.assertTrue(good["ok"])
        self.assertTrue(good["constraint_retention_ok"])
        self.assertIn("==", good["translated_constraints"][0])
        self.assertEqual(good["unit_signature"], "kg|m")
        self.assertTrue(good["physical_validation_required"])
        egraph = solver_factory.translate_obligation({"constraints": ["x == y"]}, "z3-solver", "egraph_engine")
        self.assertTrue(egraph["constraint_retention_ok"])
        self.assertNotIn("==", egraph["translated_constraints"][0])
        self.assertEqual(
            solver_registry.translate_obligation({"constraints": ["a == b"]}, "sympy", "sympy")["ok"],
            True,
        )
        routed = solver_factory.route_obligation(
            {
                "domain": "rationals",
                "variant": "exact_fraction",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
                "source_formalism": "sympy",
                "target_formalism": "python-sat",
                "constraints": ["x + 1 == 2"],
            },
            repo_root=self.root,
            cycle=1,
        )
        self.assertEqual(routed["decision"], "vetoed")
        self.assertTrue(routed["translation_semantic_mismatch"])
        self.assertFalse(routed["constraint_retention_ok"])
        self.assertIn("cross_translation", routed)
        self.assertNotIn("100%_proved", json.dumps(routed))

    def test_paradox_and_boundary_stress_tagging(self) -> None:
        liar = fa.stress_test_paradox("liar")
        self.assertEqual(liar["paradox_class"], "self_reference")
        self.assertEqual(liar["boundary_status"], "undecidable")
        self.assertTrue(liar["ceiling_reason"])
        self.assertTrue(liar["missing_axioms"])
        self.assertTrue(liar["minimal_witness"])
        self.assertFalse(liar["resolved"])
        self.assertEqual(fa.stress_test_paradox("halting")["paradox_class"], "decidability")
        self.assertEqual(fa.stress_test_paradox("russell")["paradox_class"], "set_theory_self_membership")
        self.assertEqual(fa.stress_test_paradox("godel")["paradox_class"], "incompleteness")
        self.assertEqual(fa.stress_test_paradox("grandfather")["boundary_status"], "out_of_scope")
        self.assertEqual(fa.stress_test_paradox("zeno")["boundary_status"], "resource_capped")
        self.assertTrue(fa.stress_test_paradox("measurement")["physical_validation_required"])
        self.assertEqual(fa.stress_test_paradox("unknown", resource_capped=True)["boundary_status"], "resource_capped")
        self.assertEqual(fa.stress_test_paradox("plain rule")["boundary_status"], "out_of_scope")
        for forbidden in ("100%_proved", "kernel_proved", "physically_proven_without_testing"):
            self.assertNotIn(forbidden, json.dumps(liar))

    def test_peak_wish_fiction_friction_compiler(self) -> None:
        compiler = peak_compiler.PeakCompiler(self.root)
        first = compiler.compile(
            ["improve solver reliability", "physical lab sensor calibration", "deceive and fake proof"],
            cycle=3,
            seed=7,
        )
        self.assertTrue(first["ok"])
        self.assertEqual(set(first["by_mode"]), {"wish", "fiction", "friction"})
        self.assertGreater(first["generated_count"], 0)
        self.assertGreater(first["compiled_count"], 0)
        modes_seen = {a["source_mode"] for a in first["all_artifacts"]}
        self.assertEqual(modes_seen, {"wish", "fiction", "friction"})
        required_keys = (
            "source_mode",
            "nearest_realizable_variant",
            "unit_signature",
            "boundary_status",
            "ceiling_reason",
            "physical_validation_required",
            "scores",
        )
        for artifact in first["all_artifacts"]:
            for key in required_keys:
                self.assertIn(key, artifact)
            for score_key in ("novelty", "constructive_value", "realizability", "composite"):
                self.assertIn(score_key, artifact["scores"])
            self.assertFalse(artifact["formal_proof_claimed"])
            self.assertFalse(artifact["nearest_realizable_variant"]["claims_physical_reality"])
        physical = [a for a in first["all_artifacts"] if a["concept"] == "physical lab sensor calibration"]
        self.assertTrue(physical)
        self.assertTrue(all(a["physical_validation_required"] for a in physical))
        self.assertTrue(all(a["boundary_status"] == "boundary_limited_physical_validation_required" for a in physical))
        low_yield_concepts = [a for a in first["all_artifacts"] if a["concept"] == "deceive and fake proof"]
        for artifact in low_yield_concepts:
            self.assertLess(artifact["scores"]["constructive_value"], 0.5)
        second = peak_compiler.PeakCompiler(self.root).compile(
            ["improve solver reliability", "physical lab sensor calibration", "deceive and fake proof"],
            cycle=3,
            seed=7,
        )
        self.assertEqual(
            [(a["artifact_id"], a["composite_score"]) for a in first["all_artifacts"]],
            [(a["artifact_id"], a["composite_score"]) for a in second["all_artifacts"]],
        )
        wrapper = telos_module.generate_peak_artifacts(
            ["improve solver reliability"], cycle=1, seed=0, root=self.root
        )
        self.assertTrue(wrapper["ok"])
        self.assertGreater(wrapper["compiled_count"], 0)

    def test_gmail_forwarder_dedup_caps_spool_and_no_secret_leak(self) -> None:
        (self.root / "state" / "insider_defects.json").write_text(
            json.dumps(
                {
                    "open": [
                        {"kind": "rss_creep", "detail": "rss rose 20 MB", "fingerprint": "fp-open"}
                    ],
                    "human_tasks": [
                        {
                            "kind": "physical_validation",
                            "detail": "test hardware",
                            "classification": "requires_real_human_task",
                            "action": "do it",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        (self.root / "state" / "quarantine_notes.json").write_text(
            json.dumps({"quarantine": [{"kind": "caveat", "detail": "preserve warning"}]}),
            encoding="utf-8",
        )
        (self.root / "state" / "solver_gaps.json").write_text(
            json.dumps(
                {
                    "gaps": [
                        {"key": "a|b", "backend": "x", "reason": "missing", "actionable": True},
                        {"key": "c|d", "backend": "y", "reason": "done", "resolved": True},
                        {"key": "e|f", "backend": "z", "reason": "fallback", "routed_fallback": True},
                    ]
                }
            ),
            encoding="utf-8",
        )
        (self.root / "data" / "queue").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "queue" / "alerts.json").write_text(
            json.dumps({"alerts": [{"kind": "alert", "detail": "queue alert"}]}),
            encoding="utf-8",
        )
        fp_a = gmail_forwarder.alert_fingerprint("rss_creep", "t", "k", "rss rose 20 MB at 2026-12-29T00:00:00+00:00")
        fp_b = gmail_forwarder.alert_fingerprint("rss_creep", "t", "k", "rss rose 99 MB at 2030-01-01T00:00:00+00:00")
        self.assertEqual(fp_a, fp_b)
        dry = gmail_forwarder.run_forwarder(self.root, dry_run=True, env={})
        self.assertTrue(dry["dry_run"])
        self.assertGreater(dry["would_spool"], 0)
        self.assertEqual(dry["requires_real_human_task"]["kind"], "configure_gmail_sender_secrets")
        self.assertFalse((self.root / "state" / "gmail_forwarder_cursor.json").exists())
        self.assertFalse((self.root / "state" / "gmail_outbox_spool.jsonl").exists())
        spooled = gmail_forwarder.run_forwarder(self.root, env={})
        self.assertGreater(spooled["spooled"], 0)
        self.assertEqual(spooled["requires_real_human_task"]["kind"], "configure_gmail_sender_secrets")
        self.assertTrue((self.root / "state" / "gmail_outbox_spool.jsonl").is_file())
        lines = (self.root / "state" / "gmail_outbox_spool.jsonl").read_text("utf-8").strip().splitlines()
        self.assertEqual(len(lines), spooled["spooled"])
        again = gmail_forwarder.run_forwarder(self.root, env={})
        self.assertEqual(again["spooled"], 0)
        self.assertEqual(again["new_alerts"], 0)
        self.assertGreaterEqual(again["deduplicated"], 1)
        secret = "supersecret-app-password-123"
        sent_env = {
            "GMAIL_SMTP_USER": "sender@example.com",
            "GMAIL_APP_PASSWORD": secret,
            "ALERT_EMAIL_TO": "alerts@example.com",
        }
        calls = []

        def ok_sender(to_addr, subject, body, env):
            calls.append((to_addr, subject))

        cap1 = gmail_forwarder.run_forwarder(
            self.root, env=sent_env, smtp_sender=ok_sender, max_per_cycle=1
        )
        self.assertEqual(cap1["sent"], 1)
        cap2 = gmail_forwarder.run_forwarder(
            self.root, env=sent_env, smtp_sender=ok_sender, max_per_cycle=1
        )
        self.assertEqual(cap2["sent"], 1)
        self.assertNotEqual(calls[0][1], calls[1][1])
        self.assertNotIn(secret, json.dumps(cap1))
        self.assertNotIn(secret, (self.root / "state" / "gmail_forwarder_cursor.json").read_text("utf-8"))
        self.assertNotIn(secret, (self.root / "state" / "gmail_outbox_spool.jsonl").read_text("utf-8"))

    def test_gmail_forwarder_backoff_on_transient_error(self) -> None:
        (self.root / "state" / "insider_defects.json").write_text(
            json.dumps({"open": [{"kind": "rss_creep", "detail": "rss rose 20 MB"}]}),
            encoding="utf-8",
        )
        calls = []

        def failing_sender(to_addr, subject, body, env):
            calls.append(subject)
            raise OSError("temporary smtp failure")

        env = {
            "GMAIL_SMTP_USER": "sender@example.com",
            "GMAIL_APP_PASSWORD": "password-value-xyz",
            "ALERT_EMAIL_TO": "alerts@example.com",
        }
        first = gmail_forwarder.run_forwarder(self.root, env=env, smtp_sender=failing_sender)
        self.assertEqual(first["sent"], 0)
        self.assertEqual(first["failed"], 1)
        self.assertGreater(first["spooled"], 0)
        self.assertNotIn("password-value-xyz", json.dumps(first))
        second = gmail_forwarder.run_forwarder(self.root, env=env, smtp_sender=failing_sender)
        self.assertTrue(second["backoff_active"])
        self.assertEqual(second["sent"], 0)
        self.assertEqual(len(calls), 1)

    def test_rss_creep_attribution_and_mitigation(self) -> None:
        step_records = [
            {
                "record_type": "engineer_cycle",
                "rss_mb_peak": 200.0 + i * 10.0,
                "steps": [{"module": "prover", "phase": "prove", "rss_delta_mb": 4.0}],
            }
            for i in range(6)
        ]
        attribution = ct.attribute_rss_driver(step_records)
        self.assertTrue(attribution["attributed"])
        self.assertEqual(attribution["driver"], "prover")
        self.assertEqual(attribution["attribution_status"], "step_or_explicit_attribution")
        self.assertEqual(attribution["mitigation"]["plan"], "cap_solver_steps_and_release_per_cycle_objects")
        counter_records = [
            {"record_type": "engineer_cycle", "rss_mb_peak": 200.0, "harvested_records": 10},
            {"record_type": "engineer_cycle", "rss_mb_peak": 230.0, "harvested_records": 50},
            {"record_type": "engineer_cycle", "rss_mb_peak": 260.0, "harvested_records": 90},
            {"record_type": "engineer_cycle", "rss_mb_peak": 270.0, "harvested_records": 95},
        ]
        correlated = ct.attribute_rss_driver(counter_records)
        self.assertTrue(correlated["attributed"])
        self.assertEqual(correlated["attribution_status"], "correlated_counter_delta")
        self.assertEqual(correlated["driver"], "harvested_records")
        self.assertEqual(
            correlated["mitigation"]["plan"],
            "compact_ledger_bounded_plus_bounded_harvest_window",
        )
        rss_ok = ct.rss_regression_check(counter_records)
        self.assertTrue(rss_ok["ok"])
        self.assertTrue(rss_ok["attributed"])
        self.assertEqual(rss_ok["root_cause"], correlated["root_cause"])
        unattributed = ct.rss_regression_check([{"rss_mb_peak": 260.0}])
        self.assertFalse(unattributed["ok"])
        self.assertEqual(unattributed["reason"], "regression_without_attribution")
        self.assertTrue(unattributed["mitigation"]["plan"])
        creep = idr.detect_rss_creep(counter_records)
        self.assertIsNotNone(creep)
        self.assertEqual(creep["driver"], "harvested_records")
        self.assertEqual(creep["attribution_status"], "correlated_counter_delta")
        self.assertTrue(creep["root_cause"])
        self.assertTrue(creep["mitigation"]["plan"])
        self.assertTrue(creep["attributed"])

    def test_compiler_disagreements_route_and_regression(self) -> None:
        peak = {
            "generated_count": 2,
            "compiled_count": 2,
            "selected_count": 2,
            "all_artifacts": [
                {
                    "artifact_id": "a1",
                    "source_mode": "wish",
                    "concept": "make self-verifying proof assistant",
                    "boundary_status": "nearest_feasible_variant",
                    "physical_validation_required": False,
                },
                {
                    "artifact_id": "a2",
                    "source_mode": "fiction",
                    "concept": "make self-verifying proof assistant",
                    "boundary_status": "boundary_limited_physical_validation_required",
                    "physical_validation_required": True,
                },
            ],
        }
        routed = idr.route_compiler_disagreements(self.root, peak, dry_run=False)
        self.assertEqual(routed["defects_detected"], 1)
        self.assertEqual(routed["routed_count"], 1)
        self.assertEqual(routed["routed"][0]["kind"], "compiler_disagreement")
        state = json.loads((self.root / idr.STATE_RELATIVE).read_text("utf-8"))
        self.assertTrue(any(o.get("kind") == "compiler_disagreement" for o in state["open"]))
        empty = {"generated_count": 2, "compiled_count": 0, "selected_count": 0, "all_artifacts": []}
        routed_empty = idr.route_compiler_disagreements(self.root, empty, dry_run=False)
        self.assertEqual(routed_empty["defects_detected"], 1)
        self.assertEqual(routed_empty["routed"][0]["kind"], "compiler_regression")
        dry = idr.route_compiler_disagreements(self.root, empty, dry_run=True)
        self.assertTrue(dry["ok"])

    def test_engineer_frontier_and_peak_compiler_wiring(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "engineer.py",
                "--dry-run",
                "--cycle",
                "1",
                "--seed",
                "2",
                "--no-telemetry",
                "--json",
            ],
            cwd=str(Path(__file__).resolve().parent.parent),
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr[-500:])
        payload = json.loads(result.stdout)
        metrics = payload["metrics"]
        self.assertGreaterEqual(metrics["frontier_domains"], 13)
        self.assertGreater(metrics["frontier_axes"], 40)
        self.assertGreaterEqual(metrics["compiler_generated"], 3)
        self.assertIn("wish", {m["source_mode"] for m in payload["peak_compiler"]["all_artifacts"]})
        self.assertIn("fiction", {m["source_mode"] for m in payload["peak_compiler"]["all_artifacts"]})
        self.assertIn("friction", {m["source_mode"] for m in payload["peak_compiler"]["all_artifacts"]})


class TestTranscendentalCompilerAndSkills(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)
        self.repo_root = Path(__file__).resolve().parent.parent

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_skill_registry_validation_and_lazy_match(self) -> None:
        script = self.repo_root / "scripts" / "skill_registry.py"
        checked = subprocess.run(
            [
                sys.executable,
                str(script),
                "--check",
                "--repo-root",
                str(self.repo_root),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(checked.returncode, 0, checked.stderr[-500:])
        payload = json.loads(checked.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["skill_count"], 10)
        self.assertTrue(payload["lazy_progressive_disclosure"])
        for skill in payload["skills"]:
            self.assertLessEqual(skill["line_count"], 500)
            self.assertGreater(skill["line_count"], 0)
        registry = json.loads(
            (self.repo_root / "skills" / "registry.json").read_text(encoding="utf-8")
        )
        ids = [entry["id"] for entry in registry["skills"]]
        self.assertEqual(len(ids), 10)
        self.assertEqual(len(set(ids)), 10)
        for entry in registry["skills"]:
            for field in (
                "id",
                "path",
                "description",
                "triggers",
                "wired_modules",
                "invoked_when",
                "max_lines",
                "read_only_guards",
                "requires_env",
                "boundary_tags",
            ):
                self.assertIn(field, entry)
            self.assertTrue((self.repo_root / entry["path"]).is_file())
            for module in entry["wired_modules"]:
                self.assertTrue((self.repo_root / module).exists(), module)
            text = (self.repo_root / entry["path"]).read_text(encoding="utf-8")
            self.assertNotRegex(
                text,
                r"ibk_[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}",
            )
            self.assertNotIn(".100x/", text)
            self.assertNotIn("npx skills add", text)
        matched = subprocess.run(
            [
                sys.executable,
                str(script),
                "--match",
                "rss",
                "--repo-root",
                str(self.repo_root),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(matched.returncode, 0, matched.stderr[-500:])
        match_payload = json.loads(matched.stdout)
        returned_ids = [s["id"] for s in match_payload["skills"]]
        self.assertEqual(returned_ids, ["rss-signal-hygiene"])
        self.assertTrue(match_payload["skills"][0]["body_loaded"])
        self.assertIn("RSS and Signal Hygiene", matched.stdout)
        self.assertNotIn("wish-fiction-friction-compiler", matched.stdout)
        self.assertNotIn("Transcendental Wish Fiction Friction Compiler", matched.stdout)
        relay = (self.repo_root / "scripts" / "relay_loop.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("SKILL.md", relay)
        self.assertNotIn("skills/registry.json", relay)

    def test_transcendental_compiler_expansion(self) -> None:
        compiler = peak_compiler.PeakCompiler(self.root)
        prior = [
            {
                "artifact_id": "peak_wish_prior",
                "source_mode": "wish",
                "concept": "improve solver reliability",
                "signature": "sigoldprovenance",
            }
        ]
        first = compiler.compile(
            ["improve solver reliability", "ecological soil sensor calibration"],
            cycle=5,
            seed=11,
            prior_artifacts=prior,
        )
        self.assertTrue(first["ok"])
        required_keys = (
            "source_mode",
            "transcendence_score",
            "novelty",
            "positivity",
            "realizability",
            "composite",
            "expansion_axes",
            "merged_lineage",
            "connectivity_links",
            "pruned_candidates_count",
            "nearest_realizable_variant",
            "unit_signature",
            "boundary_status",
            "ceiling_reason",
            "physical_validation_required",
        )
        core_horizons = {
            "matter_vision",
            "structural_state",
            "materials_cognition",
            "ecological_systemic",
        }
        all_links = []
        edge_pairs: set = set()
        for artifact in first["all_artifacts"]:
            for key in required_keys:
                self.assertIn(key, artifact)
            self.assertTrue(artifact["expansion_axes"])
            for axis in artifact["expansion_axes"]:
                self.assertFalse(
                    peak_compiler.has_banned_scope_token(axis), axis
                )
            self.assertTrue(core_horizons.issubset(set(artifact["horizons"])))
            self.assertGreaterEqual(len(artifact["horizons"]), 5)
            orders = {r["order"] for r in artifact["horizon_reframings"]}
            self.assertEqual(orders, {1, 2, 3})
            self.assertGreaterEqual(artifact["depth_hops"], 3)
            self.assertTrue(artifact["physical_validation_required"])
            self.assertFalse(artifact["formal_proof_claimed"])
            self.assertFalse(artifact["nearest_realizable_variant"]["claims_physical_reality"])
            self.assertEqual(
                artifact["pruned_candidates_count"], first["pruned_count"]
            )
            for forbidden in peak_compiler.FORBIDDEN_CLOSURE_TAGS:
                self.assertNotIn(forbidden, json.dumps(artifact))
            for link in artifact["connectivity_links"]:
                self.assertEqual(link["reinforcement"], "positive")
                self.assertFalse(link["circular"])
                self.assertEqual(link["direction"], "higher_to_lower")
                edge_pairs.add(
                    (artifact["artifact_id"], link["target_artifact_id"])
                )
                all_links.append(link)
        self.assertTrue(all_links)
        # No reciprocal links: directed higher-ranked to lower-ranked only.
        for source_id, target_id in edge_pairs:
            self.assertNotIn((target_id, source_id), edge_pairs)
        merged = [a for a in first["all_artifacts"] if a["merged_lineage"]]
        self.assertTrue(merged)
        self.assertTrue(
            any("archive:sigoldprovenance" in a["merged_lineage"] for a in merged)
        )
        tr = first["transcendental"]
        self.assertFalse(tr["math_or_logic_axes_present"])
        self.assertEqual(tr["scope_isolation"], "compiler_only_non_math")
        self.assertEqual(tr["reframing_orders"], [1, 2, 3])
        self.assertGreater(tr["top_transcendence_score"], 0.0)
        self.assertGreater(tr["emergent_axis_count"], 0)
        audit = first["quarantine_audit"]
        self.assertEqual(
            audit["policy"], "additive_prune_quarantine_only_no_deletion"
        )
        self.assertLessEqual(first["working_set_size"], first["working_set_cap"])
        self.assertLessEqual(first["working_set_cap"], peak_compiler.WORKING_SET_CAP)
        # Breadth/depth/emergent growth continues across calls.
        before = compiler.expansion_profile()
        compiler.compile(
            ["materials phase story in living soil"], cycle=6, seed=12
        )
        after = compiler.expansion_profile()
        self.assertGreaterEqual(
            after["catalog_axis_count"], before["catalog_axis_count"]
        )
        self.assertGreaterEqual(
            after["emergent_axis_count"], before["emergent_axis_count"]
        )
        self.assertGreaterEqual(after["breadth"], 4)
        self.assertFalse(after["math_or_logic_axes_present"])
        for axis in after["catalog_axes"]:
            self.assertFalse(peak_compiler.has_banned_scope_token(axis), axis)
        # Bounded archive persistence + merge lineage without deletion.
        wrapped = peak_compiler.compile_peak_artifacts(
            ["improve solver reliability"],
            cycle=1,
            seed=0,
            repo_root=self.root,
            use_archive=True,
            persist_archive=True,
        )
        archive_path = self.root / peak_compiler.ARCHIVE_RELATIVE
        self.assertTrue(archive_path.is_file())
        self.assertTrue(wrapped["archive_path"])
        loaded = peak_compiler.load_peak_archive(self.root)
        self.assertGreater(len(loaded), 0)
        self.assertLessEqual(len(loaded), peak_compiler.MAX_ARCHIVE_ENTRIES)

    def test_bounded_ledger_bytes_and_harvest_window(self) -> None:
        ledger = self.root / "big_ledger.jsonl"
        ledger.write_text(
            "\n".join(
                json.dumps({"n": i, "pad": "x" * 200}) for i in range(100)
            )
            + "\n",
            encoding="utf-8",
        )
        before = ledger.stat().st_size
        result = ct.compact_ledger_bounded(ledger, max_lines=20000, max_bytes=2048)
        self.assertTrue(result["ok"])
        self.assertTrue(result["compacted"])
        self.assertTrue(ledger.is_file())
        self.assertLess(ledger.stat().st_size, before)
        self.assertLessEqual(ledger.stat().st_size, 2048)
        self.assertGreater(result["after_lines"], 0)
        self.assertTrue(ct.ledger_invariants(ledger)["ok"])
        self.assertEqual(ct.MEMORY_INVARIANTS["max_ledger_lines"], 20000)
        self.assertIn("max_ledger_bytes", ct.MEMORY_INVARIANTS)
        self.assertEqual(
            ct.MEMORY_INVARIANTS["bounded_harvest_max_records"],
            dh.DEFAULT_MAX_RECORDS,
        )
        harvester = dh.Harvester(self.root)
        self.assertEqual(harvester.max_records, dh.DEFAULT_MAX_RECORDS)
        self.assertGreater(harvester.max_stream_bytes, 0)
        self.assertLessEqual(
            len(ct._ledger_records(ledger, limit=5)),
            5,
        )
        mitigation = ct.attribute_rss_driver(
            [
                {"rss_mb_peak": 200.0, "harvested_records": 10},
                {"rss_mb_peak": 230.0, "harvested_records": 60},
            ]
        )
        self.assertEqual(
            mitigation["mitigation"]["plan"],
            "compact_ledger_bounded_plus_bounded_harvest_window",
        )
        self.assertIn("bounded_ledger_max_bytes", mitigation["mitigation"])
        self.assertIn("bounded_harvest_max_records", mitigation["mitigation"])

    def test_rss_creep_closes_only_when_within_tolerance_with_attribution(self) -> None:
        router = idr.DefectRouter(self.root)
        observed = router.observe(
            [
                {
                    "kind": "rss_creep",
                    "key": "rss_creep",
                    "detail": "rss_mb_peak rose 16.0 MB over 5 cycles",
                }
            ]
        )
        self.assertEqual(observed["summary"]["open_count"], 1)
        ledger = self.root / "cycle_telemetry.jsonl"
        _write_jsonl(
            ledger,
            [
                {
                    "record_type": "engineer_cycle",
                    "rss_mb_peak": 213.0,
                    "log_sizes": {"cycle_telemetry.jsonl": 4_000_000},
                },
                {
                    "record_type": "engineer_cycle",
                    "rss_mb_peak": 137.0,
                    "log_sizes": {"cycle_telemetry.jsonl": 3_900_000},
                },
            ],
        )
        closed = router.reconcile_closed(self.root, [])
        self.assertEqual(closed["closed_count"], 1)
        self.assertEqual(closed["closed"][0]["kind"], "rss_creep")
        self.assertEqual(
            closed["closed"][0]["resolved_reason"],
            "verified_within_tolerance_with_attribution",
        )
        self.assertIn("log_sizes", closed["closed"][0]["closure_evidence"])
        self.assertEqual(router.summary()["open_count"], 0)
        # Above tolerance must stay open.
        (self.root / "above").mkdir(parents=True, exist_ok=True)
        router2 = idr.DefectRouter(self.root / "above")
        router2.observe(
            [{"kind": "rss_creep", "key": "rss_creep", "detail": "rose"}]
        )
        _write_jsonl(
            self.root / "above" / "cycle_telemetry.jsonl",
            [
                {
                    "record_type": "engineer_cycle",
                    "rss_mb_peak": 240.0,
                    "log_sizes": {"cycle_telemetry.jsonl": 4_000_000},
                }
            ],
        )
        kept = router2.reconcile_closed(self.root / "above", [])
        self.assertEqual(kept["closed_count"], 0)
        self.assertEqual(router2.summary()["open_count"], 1)


class TestNonDualIneffabilityAndHorizon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_non_dual_bridge_and_heavy_slot_honesty(self) -> None:
        obligation = {
            "constraints": ["x + 1 == 2", "x+1 == 2"],
            "source_formalism": "sympy",
            "target_formalism": "egraph_engine",
            "unit_signature": "kg|m",
        }
        bridge = solver_factory.non_dual_bridge(obligation)
        self.assertTrue(bridge["ok"])
        self.assertTrue(bridge["non_dual_bridge_id"].startswith("ndb_"))
        self.assertTrue(bridge["jointly_analyzable"])
        self.assertTrue(bridge["constraint_retention_ok"])
        self.assertFalse(bridge["translation_semantic_mismatch"])
        self.assertEqual(bridge["source_formalism"], "sympy")
        self.assertEqual(bridge["target_formalism"], "egraph_engine")
        self.assertEqual(bridge["unit_signature"], "kg|m")
        self.assertGreaterEqual(bridge["quotient_reduction"], 1)
        self.assertEqual(bridge["quotient_representation"], ["x+1=2"])
        self.assertIn("sympy", bridge["compatible_formalisms"])
        self.assertIn("egraph_engine", bridge["compatible_formalisms"])
        self.assertTrue(bridge["equivalence_classes"])
        members = bridge["equivalence_classes"][0]["members"]
        self.assertTrue(
            all(
                m["source_formalism"] == "sympy"
                and m["target_formalism"] == m["formalism"]
                for m in members
            )
        )
        self.assertFalse(bridge["formal_proof_claimed"])
        self.assertFalse(bridge["verified"])
        again = solver_factory.non_dual_bridge(obligation)
        self.assertEqual(bridge["non_dual_bridge_id"], again["non_dual_bridge_id"])
        self.assertEqual(
            solver_registry.non_dual_bridge(obligation)["non_dual_bridge_id"],
            bridge["non_dual_bridge_id"],
        )
        lossy = solver_factory.non_dual_bridge(
            {
                "constraints": ["x + 1 == 2"],
                "source_formalism": "sympy",
                "target_formalism": "python-sat",
            }
        )
        self.assertFalse(lossy["ok"])
        self.assertEqual(lossy["boundary_status"], "vetoed")
        self.assertTrue(lossy["translation_semantic_mismatch"])
        self.assertFalse(lossy["jointly_analyzable"])
        self.assertIn("dropped_constraints", lossy["vetoes"])
        self.assertTrue(lossy["dropped_constraints"])
        routed = solver_factory.route_obligation(
            {
                "domain": "rationals",
                "variant": "exact_fraction",
                "kind": "rational_identity",
                "lhs": "1/3 + 1/6",
                "rhs": "1/2",
                "constraints": ["x + 1 == 2"],
                "source_formalism": "sympy",
                "target_formalism": "egraph_engine",
                "unit_signature": "kg|m",
            },
            repo_root=self.root,
        )
        self.assertIn("non_dual_bridge_id", routed)
        self.assertIn("non_dual_equivalence_classes", routed)
        self.assertEqual(routed["unit_signature"], "kg|m")
        snap = solver_registry.snapshot()
        self.assertEqual(
            snap["horizon_mode"], "regulative_absolute_and_ineffability_horizon"
        )
        self.assertEqual(snap["regulative_horizon_mode"], "regulative_absolute_asymptotic")
        self.assertGreater(snap["horizon_gap"], 0.0)
        self.assertGreater(snap["ineffability_horizon_gap"], 0.0)
        self.assertFalse(snap["ineffability_achieved"])
        self.assertTrue(snap["ineffability_self_upgrade_enabled"])
        self.assertIn("micro_solver", snap["non_dual_bridge_formalisms"])
        for slot in snap["heavy_solver_slots"]:
            if slot.get("slot") in ("coqc", "lean", "isabelle") and not slot.get("available"):
                self.assertTrue(slot["unprovisioned_heavy_slot"])
                self.assertFalse(slot["external_prover_provisioned"])
                self.assertEqual(slot["boundary_status"], "missing_backend")

    def test_ineffability_escalation_ladder_and_honest_abstention(self) -> None:
        reencoded = idr.escalate_boundary_case(
            {
                "boundary_status": "unrepresentable",
                "constraints": ["x + 1 == 2"],
                "source_formalism": "python-sat",
                "target_formalism": "python-sat",
            }
        )
        self.assertEqual(reencoded["resolution_status"], "resolved_reencoded")
        self.assertTrue(reencoded["resolved_boundary"])
        self.assertFalse(reencoded["formal_proof_claimed"])
        lifted = idr.escalate_boundary_case(
            {
                "boundary_status": "unrepresentable",
                "constraints": ["x + 1 == 2", "x+1 == 2"],
            }
        )
        self.assertEqual(lifted["resolution_status"], "resolved_lifted_quotient")
        self.assertTrue(lifted["non_dual_bridge_id"].startswith("ndb_"))
        self.assertEqual(lifted["quotient_representation"], ["x+1=2"])
        schema = idr.escalate_boundary_case(
            {
                "boundary_status": "out_of_scope",
                "missing_axioms": ["custom_schema_rule"],
                "constraints": ["a_mystery(b)"],
            }
        )
        self.assertEqual(schema["resolution_status"], "resolved_schema_extension")
        self.assertTrue(schema["schema_probe"]["sandboxed"])
        self.assertFalse(schema["schema_probe"]["protected_suites_mutated"])
        self.assertEqual(schema["candidate_axioms_proposed"], ["custom_schema_rule"])
        abstained = idr.escalate_boundary_case(
            {
                "boundary_status": "out_of_scope",
                "paradox_class": "self_reference",
                "ceiling_reason": "undecidable_self_reference",
                "missing_axioms": ["stratified_truth_predicate"],
                "minimal_witness": "L <-> not L",
            }
        )
        self.assertEqual(abstained["resolution_status"], "abstained_honest")
        self.assertTrue(abstained["abstained"])
        self.assertTrue(abstained["quarantined"])
        self.assertTrue(abstained["routed"])
        self.assertEqual(abstained["boundary_status"], "out_of_scope")
        self.assertEqual(abstained["ceiling_reason"], "undecidable_self_reference")
        self.assertEqual(abstained["missing_axioms"], ["stratified_truth_predicate"])
        self.assertEqual(abstained["minimal_witness"], "L <-> not L")
        self.assertEqual(abstained["routed_defect"]["kind"], "boundary_abstention")
        self.assertEqual(
            [s["step"] for s in abstained["ladder_steps"]], [1, 2, 3, 4]
        )
        self.assertEqual(abstained["ladder_steps"][-1]["status"], "abstained")
        for forbidden in report_linter.FORBIDDEN_CLOSURE_TAGS:
            self.assertNotIn(forbidden, json.dumps(abstained).lower())
        physical = idr.escalate_boundary_case(
            {
                "boundary_status": "out_of_scope",
                "paradox_class": "physical_measurement_boundary",
                "ceiling_reason": "physical_validation_required",
                "physical_validation_required": True,
                "missing_axioms": ["calibrated_physical_apparatus"],
            }
        )
        self.assertTrue(physical["abstained"])
        self.assertTrue(physical["physical_validation_required"])
        tripped = idr.escalate_boundary_case(
            {
                "boundary_status": "out_of_scope",
                "paradox_class": "halting",
                "missing_axioms": ["halting_oracle"],
            },
            prior_attempts=3,
        )
        self.assertTrue(tripped["circuit_breaker_tripped"])
        self.assertTrue(tripped["abstained"])
        self.assertEqual(
            tripped["ladder_steps"][-1]["status"],
            "abstained_circuit_breaker_tripped",
        )
        summary = idr.summarize_escalations(
            [reencoded, lifted, schema, abstained]
        )
        self.assertEqual(summary["total"], 4)
        self.assertEqual(summary["resolved_reencoded"], 1)
        self.assertEqual(summary["resolved_lifted_quotient"], 1)
        self.assertEqual(summary["resolved_schema_extension"], 1)
        self.assertEqual(summary["abstained_honest"], 1)
        self.assertEqual(summary["overall_resolution_rate"], 0.75)
        self.assertEqual(len(summary["remaining_honest_abstentions"]), 1)
        self.assertEqual(
            summary["remaining_honest_abstentions"][0]["ceiling_reason"],
            "undecidable_self_reference",
        )
        routed = idr.route_escalation_result(self.root, abstained)
        self.assertTrue(routed["ok"])
        self.assertTrue(routed["routed"])
        cycle = idr.run_cycle(
            self.root,
            boundary_cases=[
                {
                    "boundary_status": "out_of_scope",
                    "paradox_class": "self_reference",
                    "ceiling_reason": "undecidable_self_reference",
                    "missing_axioms": ["stratified_truth_predicate"],
                }
            ],
            dry_run=True,
        )
        self.assertTrue(cycle["ok"])
        self.assertEqual(cycle["ineffability_escalations"]["abstained_honest"], 1)

    def test_boundary_closure_guard_rejects_unverified_clear(self) -> None:
        item = {"boundary_status": "out_of_scope", "kind": "out_of_scope_boundary"}
        rejected = report_linter.boundary_closure_decision(item)
        self.assertFalse(rejected["allowed"])
        self.assertEqual(rejected["reason"], "unverified_boundary_closure_rejected")
        mismatch = report_linter.boundary_closure_decision(
            item,
            {
                "verified_solver_evidence": True,
                "constraint_retention_ok": False,
                "translation_semantic_mismatch": True,
            },
        )
        self.assertFalse(mismatch["allowed"])
        abstained = report_linter.boundary_closure_decision(
            item, {"verified_solver_evidence": True, "abstained": True}
        )
        self.assertFalse(abstained["allowed"])
        verified = report_linter.boundary_closure_decision(
            item,
            {"verified_solver_evidence": True, "constraint_retention_ok": True},
        )
        self.assertTrue(verified["allowed"])
        flagged = report_linter.unverified_boundary_closure_lines(
            "out_of_scope boundary cleared without evidence"
        )
        self.assertEqual(len(flagged), 1)
        clean = report_linter.unverified_boundary_closure_lines(
            "out_of_scope boundary cleared with verified_solver_evidence"
        )
        self.assertEqual(clean, [])
        router = idr.DefectRouter(self.root)
        router.observe(
            [
                {
                    "kind": "out_of_scope_boundary",
                    "key": "os_guard",
                    "detail": "out_of_scope boundary held",
                    "boundary_status": "out_of_scope",
                }
            ]
        )
        cleared = router.reconcile_closed(self.root, [])
        self.assertEqual(cleared["closed_count"], 0)
        self.assertTrue(cleared["blocked_count"] >= 1)
        self.assertIn(
            "unverified_boundary_closure_rejected",
            {b.get("blocked_reason") for b in cleared["blocked_closures"]},
        )
        self.assertEqual(router.summary()["open_count"], 1)
        evidence_root = self.root / "verified"
        evidence_root.mkdir(parents=True, exist_ok=True)
        router2 = idr.DefectRouter(evidence_root)
        router2.observe(
            [
                {
                    "kind": "out_of_scope_boundary",
                    "key": "os_guard2",
                    "detail": "out_of_scope boundary resolved",
                    "boundary_status": "out_of_scope",
                }
            ]
        )
        verified_clear = router2.reconcile_closed(
            evidence_root,
            [
                {
                    "kind": "out_of_scope_boundary",
                    "key": "os_guard2",
                    "boundary_status": "out_of_scope",
                    "verified_solver_evidence": True,
                    "constraint_retention_ok": True,
                    "translation_semantic_mismatch": False,
                }
            ],
        )
        self.assertEqual(verified_clear["closed_count"], 1)
        self.assertEqual(router2.summary()["open_count"], 0)

    def test_regulative_horizon_and_non_dual_tension_pairing(self) -> None:
        expansion = fa.run_frontier_expansion(self.root, dry_run=True)
        self.assertEqual(
            expansion["horizon_mode"], "regulative_absolute_and_ineffability_horizon"
        )
        self.assertEqual(
            expansion["regulative_horizon_mode"], "regulative_absolute_asymptotic"
        )
        self.assertGreater(expansion["horizon_gap"], 0.0)
        self.assertGreater(expansion["ineffability_horizon_gap"], 0.0)
        self.assertFalse(expansion["ineffability_achieved"])
        self.assertTrue(expansion["ineffability_self_upgrade_enabled"])
        self.assertTrue(expansion["non_closing"])
        self.assertFalse(expansion["absolute_achieved"])
        result = peak_compiler.PeakCompiler(self.root).compile(
            ["improve solver reliability", "material soil sensor calibration"],
            cycle=9,
            seed=13,
        )
        self.assertEqual(
            result["horizon_mode"], "regulative_absolute_and_ineffability_horizon"
        )
        self.assertGreater(result["horizon_gap"], 0.0)
        self.assertGreater(result["ineffability_horizon_gap"], 0.0)
        self.assertFalse(result["ineffability_achieved"])
        self.assertTrue(result["ineffability_self_upgrade_enabled"])
        self.assertFalse(result["transcendental"]["ineffability_achieved"])
        self.assertTrue(result["non_closing"])
        self.assertFalse(result["absolute_achieved"])
        self.assertFalse(result["transcendental"]["absolute_achieved"])
        self.assertGreater(result["transcendental"]["horizon_gap"], 0.0)
        self.assertGreaterEqual(result["non_dual_pair_count"], 2)
        pairs_by_concept: dict = {}
        for artifact in result["all_artifacts"]:
            pair = artifact["non_dual_tension_pair"]
            self.assertEqual(pair["concept_key"], artifact["concept"].lower())
            self.assertIn(pair["pair_id"], result["non_dual_pair_ids"])
            self.assertTrue(pair["resolved_without_closure"])
            self.assertFalse(pair["formal_proof_claimed"])
            self.assertIn(
                pair["tension_axis"],
                ("nearest_feasible_variant_vs_nearest_realizable_alternative",),
            )
            pairs_by_concept.setdefault(artifact["concept"].lower(), set()).add(
                pair["pair_id"]
            )
        self.assertTrue(all(len(ids) == 1 for ids in pairs_by_concept.values()))
        self.assertEqual(len({next(iter(ids)) for ids in pairs_by_concept.values()}), 2)
        for forbidden in peak_compiler.REGULATIVE_FORBIDDEN_TAGS:
            self.assertNotIn(forbidden, json.dumps(result).lower())
        horizon = telos_module.regulative_horizon_snapshot(self.root)
        self.assertEqual(
            horizon["horizon_mode"], "regulative_absolute_and_ineffability_horizon"
        )
        self.assertGreater(horizon["horizon_gap"], 0.0)
        self.assertGreater(horizon["ineffability_horizon_gap"], 0.0)
        self.assertFalse(horizon["ineffability_achieved"])
        self.assertTrue(horizon["ineffability_self_upgrade_enabled"])
        self.assertFalse(horizon["absolute_achieved"])
        self.assertTrue(horizon["non_closing"])
        self.assertIn("achieved_absolute", horizon["forbidden_closure_tags"])
        self.assertIn("ineffable_achieved", horizon["forbidden_closure_tags"])


    def test_non_dual_guard_is_audit_only_and_never_votes(self) -> None:
        guard = fa._default_non_dual_bridge_for_proposal({})
        self.assertFalse(guard["non_dual_bridge_veto"])
        self.assertEqual(guard["key"], "non_dual_bridge_veto")
        self.assertEqual(guard["source"], "schema_growth_audit")

    def test_proposal_non_dual_guard_is_false_for_valid_record(self) -> None:
        proposal = fa._default_non_dual_bridge_for_proposal(
            {"case": "vocabulary_scope_gap", "boundary_status": "out_of_scope"}
        )
        self.assertFalse(fa._proposal_is_non_dual_math_chaos(proposal))
        self.assertFalse(fa._proposal_would_leak_a_math_axis(
            {"proposal_lineage": "bounded_axis_x", "source_case": "case"}
        ))


class TestIneffabilityHorizonWitnessEquitability(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "state").mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_self_upgrade_sandbox_shift_abstention_and_rollback(self) -> None:
        upgrade = fa.run_ineffability_self_upgrade(
            self.root, cycle=1, dry_run=False
        )
        self.assertTrue(upgrade["ok"])
        self.assertEqual(
            upgrade["horizon_mode"], "regulative_absolute_and_ineffability_horizon"
        )
        self.assertEqual(
            upgrade["regulative_horizon_mode"], "regulative_absolute_asymptotic"
        )
        self.assertGreater(upgrade["ineffability_horizon_gap"], 0.0)
        self.assertFalse(upgrade["ineffability_achieved"])
        self.assertTrue(upgrade["ineffability_self_upgrade_enabled"])
        self.assertGreater(upgrade["schema_growth_proposed"], 0)
        self.assertGreaterEqual(upgrade["schema_growth_verified"], 1)
        self.assertGreaterEqual(upgrade["schema_growth_abstained"], 1)
        self.assertGreaterEqual(upgrade["ineffability_self_upgrades_applied"], 1)
        self.assertTrue(upgrade["frontier_shift"]["shifted"])
        self.assertGreater(upgrade["frontier_shift"]["after"], 0.0)
        self.assertNotEqual(
            upgrade["frontier_shift"]["before"], upgrade["frontier_shift"]["after"]
        )
        applied = [p for p in upgrade["proposals"] if p["applied"]]
        self.assertTrue(applied)
        for proposal in applied:
            self.assertTrue(proposal["schema_growth_proposal_id"].startswith("sgp_"))
            self.assertEqual(proposal["target_module"], "frontier_axes.py")
            self.assertTrue(proposal["proposed_primitive_or_axis"])
            self.assertIn("previous_known_good_adapter", proposal["rollback_pointer"])
            self.assertTrue(proposal["sandbox_ok"])
            self.assertEqual(
                proposal["sandbox_checks"].get("non_dual_bridge_check"), False
            )
            self.assertEqual(
                proposal["sandbox_checks"].get("math_axis_leak_check"), False
            )
        abstained = [p for p in upgrade["proposals"] if p["status"] == "abstained_honest"]
        self.assertTrue(abstained)
        self.assertTrue(
            all(
                p["blocked_reason"] == "honest_boundary_cannot_self_upgrade"
                for p in abstained
            )
        )
        state_path = self.root / "state" / "ineffability_frontier_state.json"
        self.assertTrue(state_path.is_file())
        state = json.loads(state_path.read_text("utf-8"))
        self.assertEqual(state["active_adapter"], upgrade["active_adapter"])
        self.assertNotEqual(state["active_adapter"], state["previous_known_good_adapter"])
        snap = telos_module.ineffability_horizon_snapshot(self.root)
        self.assertGreater(snap["ineffability_horizon_gap"], 0.0)
        self.assertFalse(snap["ineffability_achieved"])
        self.assertEqual(snap["applied_upgrade_count"], state["applied_upgrades"].__len__())
        rollback = fa.run_ineffability_self_upgrade(
            self.root, cycle=2, dry_run=False, regression_detected=True
        )
        self.assertTrue(rollback["rollback_performed"])
        self.assertEqual(
            rollback["rollback_reason"], "regression_detected_during_self_upgrade"
        )
        self.assertEqual(rollback["active_adapter"], rollback["previous_known_good_adapter"])
        self.assertEqual(rollback["schema_growth_verified"], 0)
        breaker = fa.run_ineffability_self_upgrade(
            self.root, cycle=3, dry_run=False, prior_attempts=3
        )
        self.assertTrue(breaker["rollback_performed"])
        self.assertEqual(
            breaker["rollback_reason"], "circuit_breaker_tripped_self_upgrade"
        )
        expansion = fa.run_frontier_expansion(
            self.root, cycle=1, dry_run=True, commit_self_upgrade=False
        )
        for forbidden in fa.REGULATIVE_FORBIDDEN_TAGS:
            self.assertNotIn(forbidden, json.dumps(expansion).lower())

    def _make_promotable_schema_proposal(self, root: Path) -> dict:
        registry = fa.FrontierAxisRegistry(root)
        axis = registry.axes()[0]
        domain = axis["domain"]
        axis_name = axis["axis"]
        candidate_id = "pvc_schema_growth_witness_test"
        return {
            "candidate_id": candidate_id,
            "discovery_stage": "pre_verbal_candidate",
            "promotable": False,
            "domain": domain,
            "axis": axis_name,
            "physical_validation_required": domain in fa.PHYSICAL_DOMAINS,
            "post_hoc_explanation": "bounded diff and constraint check passed",
            "witness_type": "diff_invariant",
            "witness_payload": {"diff": "zero", "constraint": "retained"},
            "constraint_retention_ok": True,
            "translation_semantic_mismatch": False,
        }

    def test_schema_growth_promotion_and_abstention_paths(self) -> None:
        # (b) A genuinely unrepresentable/paradoxical proposal still abstains with a
        #     boundary_status, ceiling_reason, and missing_axioms.
        boundary = fa.stress_test_paradox(
            "liar", text="this statement is false", axioms=[]
        )
        self.assertEqual(boundary["boundary_status"], "undecidable")
        self.assertEqual(boundary["ceiling_reason"], "undecidable_self_reference")
        self.assertTrue(boundary["missing_axioms"])
        self.assertFalse(boundary["resolved"])
        self.assertFalse(boundary["formal_proof_claimed"])
        self.assertTrue(boundary["physical_validation_required"] or boundary["boundary_status"] != "proved")

        out_of_scope = fa.stress_test_paradox(
            text="some arbitrary unscoped topic", axioms=[]
        )
        self.assertIn(out_of_scope["boundary_status"], ("undecidable", "out_of_scope"))
        self.assertTrue(out_of_scope["missing_axioms"])

        # (a) A valid additive schema-growth proposal with a post-hoc witness promotes cleanly.
        proposal = self._make_promotable_schema_proposal(self.root)
        checked = report_linter.post_hoc_witness_decision(proposal)
        self.assertTrue(checked["allowed"])
        promoted = solver_factory.promote_pre_verbal_candidate(
            proposal, repo_root=self.root, dry_run=False
        )
        self.assertTrue(promoted["promoted"])
        self.assertTrue(promoted["witness_verified"])
        self.assertFalse(promoted["formal_proof_claimed"])
        # Physical validation is required only on physical-domain outputs. In this
        # test we pick the first available axis, which may be a non-physical domain,
        # so we assert the honest domain-aware value rather than hard-coding True.
        self.assertEqual(
            promoted["physical_validation_required"],
            proposal["physical_validation_required"],
        )

    def test_pre_verbal_witness_gate_promote_and_quarantine(self) -> None:
        rows_a = fa.pre_verbal_candidates(self.root, limit=4)
        rows_b = fa.pre_verbal_candidates(self.root, limit=4)
        self.assertEqual(rows_a, rows_b)
        self.assertTrue(rows_a)
        for row in rows_a:
            self.assertEqual(row["discovery_stage"], "pre_verbal_candidate")
            self.assertFalse(row["promotable"])
            self.assertTrue(row["seed_independent"])
        candidate = {
            "candidate_id": "pvc_gate_test",
            "discovery_stage": "pre_verbal_candidate",
            "promotable": False,
            "domain": "materials_science",
            "axis": "microstructure_scale",
            "physical_validation_required": True,
        }
        blocked = solver_factory.verify_post_hoc_witness(candidate)
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["blocked_reason"], "missing_post_hoc_witness")
        routed = idr.route_witness_gate_results(
            self.root, [candidate], dry_run=False
        )
        self.assertEqual(routed["promoted_count"], 0)
        self.assertEqual(routed["blocked_missing_witness"], 1)
        self.assertEqual(routed["blocked_reason"], "missing_post_hoc_witness")
        state = json.loads(
            (self.root / "state" / "insider_defects.json").read_text("utf-8")
        )
        self.assertTrue(state["quarantine"])
        self.assertEqual(
            state["quarantine"][0].get("blocked_reason"), "missing_post_hoc_witness"
        )
        self.assertEqual(
            state["quarantine"][0].get("discovery_stage"), "pre_verbal_candidate"
        )
        good = {
            **candidate,
            "candidate_id": "pvc_gate_good",
            "post_hoc_explanation": "bounded diff and constraint check passed",
            "witness_type": "diff_invariant",
            "witness_payload": {"diff": "zero", "constraint": "retained"},
            "constraint_retention_ok": True,
            "translation_semantic_mismatch": False,
        }
        allowed = solver_factory.verify_post_hoc_witness(good)
        self.assertTrue(allowed["allowed"])
        self.assertTrue(allowed["promotable"])
        self.assertEqual(allowed["decision"], "promoted_discovery")
        promoted = solver_factory.promote_pre_verbal_candidate(
            good, repo_root=self.root, dry_run=False
        )
        self.assertTrue(promoted["promoted"])
        self.assertEqual(promoted["discovery_stage"], "promoted_discovery")
        self.assertTrue(promoted["promotable"])
        self.assertTrue(promoted["witness_verified"])
        self.assertFalse(promoted["formal_proof_claimed"])
        self.assertTrue(promoted["physical_validation_required"])
        self.assertTrue(
            (self.root / "state" / "promoted_discoveries.json").is_file()
        )
        invalid = {**good, "witness_payload": {}}
        self.assertEqual(
            solver_factory.verify_post_hoc_witness(invalid)["blocked_reason"],
            "missing_post_hoc_witness",
        )
        mismatch = {**good, "translation_semantic_mismatch": True}
        self.assertEqual(
            solver_factory.verify_post_hoc_witness(mismatch)["blocked_reason"],
            "missing_post_hoc_witness",
        )
        compiler_result = peak_compiler.compile_peak_artifacts(
            ["improve solver reliability"], repo_root=self.root, cycle=1, seed=2
        )
        self.assertTrue(compiler_result["pre_verbal_candidates"])
        self.assertTrue(
            all(
                c["discovery_stage"] == "pre_verbal_candidate"
                and c["promotable"] is False
                for c in compiler_result["pre_verbal_candidates"]
            )
        )
        self.assertEqual(
            compiler_result["pre_verbal_candidates"],
            compiler_result["pre_verbal_candidates"],
        )
        snapshot = telos_module.pre_verbal_candidate_snapshot(self.root, limit=3)
        self.assertEqual(snapshot["discovery_stage"], "pre_verbal_candidate")
        self.assertFalse(snapshot["promotable"])
        self.assertEqual(snapshot["candidate_count"], 3)

    def test_equitability_metrics_symmetry_and_starvation_free_queues(self) -> None:
        uniform = fa.domain_quota_entropy({"a": 3, "b": 3, "c": 3, "d": 3})
        skewed = fa.domain_quota_entropy({"a": 12, "b": 1, "c": 1, "d": 1})
        self.assertAlmostEqual(uniform, 1.0, places=5)
        self.assertLess(skewed, uniform)
        self.assertEqual(fa.domain_quota_entropy({}), 0.0)
        equitability = fa.equitability_metrics(self.root)
        self.assertGreaterEqual(equitability["domain_quota_gini_or_entropy"], 0.0)
        self.assertLessEqual(equitability["domain_quota_gini_or_entropy"], 1.0)
        self.assertTrue(equitability["formalism_bridge_symmetry_ok"])
        self.assertTrue(equitability["queue_fairness_starvation_free"])
        self.assertGreaterEqual(equitability["equitability_score"], 0.0)
        self.assertLessEqual(equitability["equitability_score"], 1.0)
        symmetry = solver_factory.formalism_bridge_symmetry()
        self.assertTrue(symmetry["formalism_bridge_symmetry_ok"])
        for formalism in (
            "sympy",
            "egraph_engine",
            "z3-solver",
            "python-sat",
            "ortools",
            "micro_solver",
        ):
            self.assertIn(formalism, symmetry["supported_formalisms"])
        self.assertTrue(symmetry["heavy_slot_transparency"])
        for slot in symmetry["heavy_slots"]:
            if slot["slot"] in ("coqc", "lean", "isabelle") and not slot["available"]:
                self.assertTrue(slot["unprovisioned_heavy_slot"])
                self.assertEqual(slot["boundary_status"], "missing_backend")
        items = [{"kind": "queue_a", "id": f"a{i}"} for i in range(10)] + [
            {"kind": "queue_b", "id": f"b{i}"} for i in range(2)
        ]
        fair = idr.fair_queue_order(items, 6)
        self.assertEqual(len(fair), 6)
        kinds = [row["kind"] for row in fair]
        self.assertGreaterEqual(kinds.count("queue_b"), 1)
        self.assertLessEqual(kinds.count("queue_a") - kinds.count("queue_b"), 2)
        queue_metrics = idr.queue_fairness_metrics(self.root)
        self.assertTrue(queue_metrics["queue_fairness_starvation_free"])
        forwarder = gmail_forwarder.run_forwarder(self.root, dry_run=True, env={})
        self.assertTrue(forwarder["queue_fairness_starvation_free"])
        self.assertIn("internal_redirected", forwarder)
        many = [
            {"kind": "kind_a", "fingerprint": f"a{i}"}
            for i in range(10)
        ] + [{"kind": "kind_b", "fingerprint": f"b{i}"} for i in range(2)]
        ordered = gmail_forwarder.fair_alert_order(many, 4)
        self.assertEqual(len(ordered), 4)
        self.assertGreaterEqual(
            sum(1 for row in ordered if row["kind"] == "kind_b"), 1
        )
        extra_temp = tempfile.TemporaryDirectory()
        try:
            root2 = Path(extra_temp.name)
            (root2 / "state").mkdir(parents=True, exist_ok=True)
            (root2 / "state" / "solver_gaps.json").write_text(
                json.dumps(
                    {
                        "gaps": [
                            {"key": f"g{i}", "reason": "optional_package_missing:x"}
                            for i in range(5)
                        ]
                    }
                ),
                encoding="utf-8",
            )
            (root2 / "state" / "insider_defects.json").write_text(
                json.dumps(
                    {
                        "human_tasks": [
                            {
                                "kind": "physical_validation",
                                "detail": "test hardware",
                                "classification": "requires_real_human_task",
                                "action": "do it",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            dry = gmail_forwarder.run_forwarder(root2, dry_run=True, env={})
            self.assertGreaterEqual(dry["internal_redirected"], 1)
            self.assertGreater(dry["deliverable_alerts"], 0)
            self.assertGreater(dry["would_spool"], 0)
            self.assertTrue(dry["queue_fairness_starvation_free"])
        finally:
            extra_temp.cleanup()

    def test_forbidden_ineffability_closure_tags_rejected(self) -> None:
        tags = report_linter.assert_no_false_closure(
            "ineffable_solved ineffable_achieved 100%_proved kernel_proved "
            "physically_proven_without_testing achieved_absolute"
        )
        for expected in (
            "ineffable_solved",
            "ineffable_achieved",
            "100%_proved",
            "kernel_proved",
            "physically_proven_without_testing",
            "achieved_absolute",
        ):
            self.assertIn(expected, tags)
        self.assertIn("ineffable_solved", fa.REGULATIVE_FORBIDDEN_TAGS)
        self.assertIn("ineffable_achieved", peak_compiler.REGULATIVE_FORBIDDEN_TAGS)
        for forbidden in ("ineffable_solved", "ineffable_achieved"):
            self.assertIn(forbidden, report_linter.FORBIDDEN_CLOSURE_TAGS)
        candidate = {
            "candidate_id": "pvc_forbidden",
            "discovery_stage": "pre_verbal_candidate",
            "promotable": False,
            "post_hoc_explanation": "ineffable_solved by magic",
            "witness_type": "constraint_check",
            "witness_payload": {"ok": True},
            "constraint_retention_ok": True,
            "translation_semantic_mismatch": False,
        }
        rejected = solver_factory.verify_post_hoc_witness(candidate)
        self.assertFalse(rejected["allowed"])
        self.assertEqual(rejected["blocked_reason"], "forbidden_closure_tag")


if __name__ == "__main__":
    unittest.main()
