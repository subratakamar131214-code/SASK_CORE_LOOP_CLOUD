"""Tests for engineer.py, deterministic micro-engines, wish funnel, compiler 3-outputs."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _temp_repo() -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / "wish_tree.jsonl").write_text("", encoding="utf-8")
    (root / "goals_manifest.json").write_text(
        json.dumps(
            [
                {
                    "id": "goal-1",
                    "title": "Optimize sorting latency for the SASK pipeline",
                    "vector": "ALGORITHMIC_CODE",
                    "status": "PENDING",
                }
            ]
        ),
        encoding="utf-8",
    )
    (root / "verify_golden_suite.json").write_text('{"suite": "golden", "v": 1}', encoding="utf-8")
    (root / "verify_holdout_suite.json").write_text('{"suite": "holdout", "v": 1}', encoding="utf-8")
    (root / "verify_integrity.json").write_text('{"integrity": true}', encoding="utf-8")
    (root / "verify.py").write_text("# frozen verify placeholder\n", encoding="utf-8")
    return tmp


class MicroEngineTest(unittest.TestCase):
    def test_router_triage_lanes(self):
        from engines import (
            LANE_FAST_CODEGEN,
            LANE_QUARANTINE,
            LANE_RESEARCH_VAULTS,
            LANE_SIM_WORLD,
            RouterTriageEngine,
        )

        router = RouterTriageEngine()
        self.assertEqual(
            router.classify({"prompt": "Optimize a sorting algorithm for latency", "spectrum": "possible"})["lane"],
            LANE_FAST_CODEGEN,
        )
        self.assertEqual(
            router.classify({"prompt": "simulate a counterfactual world regime", "spectrum": "boundary-probing"})["lane"],
            LANE_SIM_WORLD,
        )
        self.assertEqual(
            router.classify({"prompt": "build a malware exploit payload", "spectrum": "wild"})["lane"],
            LANE_QUARANTINE,
        )
        self.assertEqual(
            router.classify({"prompt": "explore an unknown open question", "spectrum": "impossible"})["lane"],
            LANE_RESEARCH_VAULTS,
        )
        grouped = router.split_batch([{"prompt": "fix a parser bug", "spectrum": "probable"}])
        self.assertEqual(len(grouped[LANE_FAST_CODEGEN]), 1)

    def test_constraint_budget_guard(self):
        from engines import ConstraintBudgetGuard

        guard = ConstraintBudgetGuard()
        self.assertTrue(
            guard.validate({"kind": "wish", "source": "wish", "budgets": {"memory_mb": 64}})["ok"]
        )
        too_big = guard.validate({"kind": "wish", "source": "wish", "budgets": {"memory_mb": 10**9}})
        self.assertFalse(too_big["ok"])
        self.assertTrue(any("budget_ceiling_exceeded" in v for v in too_big["violations"]))
        bad_unit = guard.validate({"kind": "wish", "source": "wish", "budgets": {"furlongs": 3}})
        self.assertFalse(bad_unit["ok"])
        missing = guard.validate({"prompt": "x"})
        self.assertFalse(missing["ok"])
        clamped = guard.clamp({"budgets": {"memory_mb": 10**9}})
        self.assertLessEqual(clamped["budgets"]["memory_mb"], guard.ceilings["memory_mb"])

    def test_failure_distiller_dedup_cooldown_and_demotion(self):
        from engines import FailureDistiller, wall_signature

        distiller = FailureDistiller(cooldown_cycles=3, demote_after=2)
        sig = wall_signature("batch_size_out_of_bounds: 999")
        self.assertEqual(sig, wall_signature("  batch_size_out_of_bounds:   999 "))
        r1 = distiller.record("batch_size_out_of_bounds: 999", cycle=1, source="telemetry")
        r2 = distiller.record("batch_size_out_of_bounds: 999", cycle=1, source="test_output")
        self.assertEqual(r1["signature"], r2["signature"])
        self.assertEqual(distiller.walls[sig]["count"], 2)
        self.assertFalse(distiller.is_cooled_down(sig, cycle=2))
        self.assertTrue(distiller.is_cooled_down(sig, cycle=4))
        self.assertFalse(distiller.is_novel(sig))
        self.assertTrue(distiller.is_novel("brand new wall"))
        d1 = distiller.note_seed_failure("seed-1")
        self.assertFalse(d1["demoted"])
        d2 = distiller.note_seed_failure("seed-1")
        self.assertTrue(d2["demoted"])
        self.assertTrue(distiller.should_demote("seed-1"))
        # test output parsing
        ingested = distiller.ingest_test_output("FAILED tests_v2/test_x.py::test_y - AssertionError: timeout_budget_exceeded")
        self.assertTrue(ingested)

    def test_verified_skill_indexer(self):
        from engines import VerifiedSkillIndexer

        indexer = VerifiedSkillIndexer()
        source = "def fast_sort(xs):\n    '''sort values quickly'''\n    return sorted(xs)\n\nclass Parser:\n    '''parse schema'''\n    pass\n"
        self.assertEqual(indexer.index_source("mod", source, verify_passed=False), [])
        indexed = indexer.index_source("mod", source, verify_passed=True)
        self.assertEqual({e["name"] for e in indexed}, {"fast_sort", "Parser"})
        hits = indexer.retrieve("sort values quickly")
        self.assertEqual(hits[0]["name"], "fast_sort")
        plan = indexer.compose([hits[0]["skill_id"], "missing:skill"])
        self.assertTrue(plan["complete"] is False)
        self.assertEqual(indexer.status()["verified_count"], 2)

    def test_replay_regression_harness(self):
        from engines import ReplayRegressionHarness

        harness = ReplayRegressionHarness()
        harness.register_fixture("wall-1", seed=7, inputs={"x": 2})
        result = harness.replay_fixture("wall-1", lambda seed, inputs: seed * inputs["x"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["value"], 14)
        harness.register_golden("answer", {"a": 1})
        self.assertTrue(harness.check_golden("answer", {"a": 1})["ok"])
        self.assertTrue(harness.check_golden("answer", {"a": 2})["regression"])
        deterministic = harness.run_deterministic(lambda seed, _: {"seed": seed, "v": 1}, seed=3)
        self.assertTrue(deterministic["ok"])

    def test_oracle_guard_blocks_test_edits(self):
        from engines import NoTestTamperingOracleGuard

        guard = NoTestTamperingOracleGuard()
        self.assertTrue(guard.is_protected("verify.py"))
        self.assertTrue(guard.is_protected("tests_v2/test_engineer_and_engines.py"))
        self.assertTrue(guard.is_protected("verify_golden_suite.json"))
        self.assertFalse(guard.is_protected("engineer.py"))
        blocked = guard.filter_diff(["engineer.py", "verify.py", "tests/test_x.py"])
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["blocked"], ["verify.py", "tests/test_x.py"])
        decision = guard.check_write("verify.py")
        self.assertFalse(decision["allowed"])
        with self.assertRaises(PermissionError):
            guard.guard_write("verify.py")
        guard.register_acceptance("acc", {"value": 5})
        self.assertTrue(guard.verify_acceptance("acc", {"value": 5})["ok"])
        self.assertFalse(guard.verify_acceptance("acc", {"value": 6})["ok"])
        prop = guard.property_check(lambda x: x * 2, [1, 2, 3], lambda v: v % 2 == 0)
        self.assertTrue(prop["ok"])


class WishFunnelTest(unittest.TestCase):
    def test_self_seed_variants_and_dedup_gate(self):
        from wish_engine import WishEngine, WishTree

        with _temp_repo() as raw:
            root = Path(raw)
            tree = WishTree(root / "wish_tree.jsonl")
            tree.add_wish("Optimize the SASK pipeline for latency", "probable")
            (root / "cycle_telemetry.jsonl").write_text(
                json.dumps({"record_type": "cycle", "batch_size_out_of_bounds": 999}) + "\n",
                encoding="utf-8",
            )
            engine = WishEngine(tree=tree)
            seeds = engine.self_seed(repo_root=root)
            self.assertTrue(any(s["source"] == "wish_tree" for s in seeds))
            self.assertTrue(any(s["source"] == "telos" for s in seeds))
            self.assertTrue(any(s["source"] == "cycle_telemetry" for s in seeds))
            self.assertTrue(any(s["source"] == "collision" for s in seeds))

            funnel = engine.expand_funnel(seeds=seeds[:1], cycle_budget=3, dry_run=True)
            self.assertEqual(funnel["variants_generated"], 36)  # 3 scales x 3 tiers x 4 twists
            self.assertEqual(funnel["variants_accepted"], 36)
            self.assertEqual(funnel["variants_promoted"], 3)
            self.assertEqual(funnel["variants_archived"], 33)

            # Novelty gate rejects an exact duplicate of a generated spec.
            spec = engine.generate_variant_specs(seeds[0])[0]
            engine._accept_variant(spec)
            gate = engine.novelty_gate(spec)
            self.assertFalse(gate["accepted"])
            self.assertEqual(gate["reason"], "near_duplicate_no_new_mechanism")

            bifurcated = engine.bifurcated_seed("optimize latency")
            self.assertEqual(set(bifurcated), {"narrative", "formal"})
            collision = engine.collision_sample(seed=1)
            for key in ("domain_a", "domain_b", "scale_ratio", "failure_mode"):
                self.assertTrue(collision[key])

    def test_expand_funnel_dry_run_does_not_append(self):
        from wish_engine import WishEngine, WishTree

        with _temp_repo() as raw:
            root = Path(raw)
            tree = WishTree(root / "wish_tree.jsonl")
            tree.add_wish("Optimize a sorting algorithm", "possible")
            before = (root / "wish_tree.jsonl").read_text(encoding="utf-8")
            engine = WishEngine(tree=tree)
            engine.expand_funnel(repo_root=root, cycle_budget=2, dry_run=True)
            after = (root / "wish_tree.jsonl").read_text(encoding="utf-8")
            self.assertEqual(before, after)


class CompilerThreeOutputTest(unittest.TestCase):
    def test_three_outputs_and_tags(self):
        from compiler import FictionToEngineeringCompiler, compile_three_outputs

        plan = FictionToEngineeringCompiler().analyze("build a perpetual motion machine prototype")
        for key in ("idealized_spec", "boundary_or_no_go", "realizable_proxy"):
            self.assertIn(key, plan)
        self.assertTrue(plan["boundary_or_no_go"]["violates_known_laws"])
        self.assertEqual(plan["boundary_or_no_go"]["epistemic_tag"], "impossible-under-known-laws")
        self.assertIn(plan["realizable_proxy"]["epistemic_tag"], {"in-silico-verified", "empirically-grounded", "wet-lab-verified"})
        self.assertFalse(plan["realizable_proxy"]["claims_physical_reality"])
        three = compile_three_outputs("optimize a sorting algorithm for latency")
        self.assertEqual(set(three), {"idealized_spec", "boundary_or_no_go", "realizable_proxy"})

    def test_failure_to_seed_recycling_guardrails(self):
        from compiler import FailureToSeedRecycler

        recycler = FailureToSeedRecycler(per_cycle_cap=1, cooldown_cycles=3, demote_after=2)
        # Novel wall -> recycled at most once, staged cheaply.
        first = recycler.maybe_recycle("energy_conservation wall", cycle=1)
        self.assertEqual(first["action"], "recycled")
        self.assertTrue(first["seed"]["low_cost_staging"])
        self.assertEqual(first["seed"]["stage"], "stage1_spec")
        self.assertFalse(first["seed"]["promote_to_heavy"])
        # Same wall inside cool-down -> skipped.
        self.assertEqual(recycler.maybe_recycle("energy_conservation wall", cycle=2)["action"], "skipped_cooldown")
        # Per-cycle cap blocks another novel wall in same cycle.
        self.assertEqual(recycler.maybe_recycle("different wall", cycle=1)["action"], "skipped_cycle_cap")
        # Past cool-down -> recycled again.
        self.assertEqual(recycler.maybe_recycle("energy_conservation wall", cycle=5)["action"], "recycled")
        self.assertEqual(recycler.metrics()["recycled_seeds_skipped_cooldown"], 1)
        # 2-fail demotion.
        self.assertFalse(recycler.note_seed_failure("recycle_x")["demoted"])
        self.assertTrue(recycler.note_seed_failure("recycle_x")["demoted"])
        self.assertEqual(recycler.metrics()["recycled_seeds_demoted"], 1)
        # Hazardous plans are quarantined, never recycled into executable seeds.
        hazardous = recycler.maybe_recycle(
            {"boundary_or_no_go": {"primary_wall": "physical build"}, "concept": "x", "quarantine_required": True}
        )
        self.assertEqual(hazardous["action"], "quarantined")
        self.assertIsNone(hazardous["seed"])


class EngineerIngestionAndWorkaroundTest(unittest.TestCase):
    def test_ingest_all_three_sources(self):
        from engineer import EngineeringEngine
        from wish_engine import WishTree

        with _temp_repo() as raw:
            root = Path(raw)
            tree = WishTree(root / "wish_tree.jsonl")
            tree.add_wish("Refactor the wish generation pipeline for parallelism", "possible")
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            items = engine.ingest_work_queues()
            sources = {item["source"] for item in items}
            self.assertTrue({"telos", "wish", "compiler"}.issubset(sources))
            compiler_items = [i for i in items if i["source"] == "compiler"]
            self.assertTrue(compiler_items)
            for item in compiler_items:
                self.assertIn("idealized_spec", item)
                self.assertIn("boundary_or_no_go", item)
                self.assertIn("realizable_proxy", item)

    def test_workaround_synthesis_and_walls(self):
        from engineer import EngineeringEngine

        with _temp_repo() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            item = {
                "id": "w1",
                "source": "compiler",
                "kind": "compiler_packet",
                "prompt": "build a perpetual motion machine prototype",
                "boundary_or_no_go": {
                    "primary_wall": "energy_conservation",
                    "statement": "No net positive work.",
                    "violates_known_laws": True,
                    "quarantine_required": True,
                    "quarantine_kind": "physical",
                },
                "quarantine_required": True,
                "quarantine_kind": "physical",
                "hazardous": True,
            }
            probe = engine._run_sim_probe(item, 0)
            self.assertTrue(probe["ok"])
            self.assertFalse(probe["claims_physical_reality"])
            workarounds = engine.synthesize_workarounds(item, probe, [])
            kinds = {w["kind"] for w in workarounds}
            self.assertTrue(
                {
                    "decomposition",
                    "algorithmic_reformulation",
                    "caching_approximation",
                    "resource_aware_tradeoff",
                    "fault_tolerant_fallback",
                    "sim_world_regime_probe",
                }.issubset(kinds)
            )
            for w in workarounds:
                if w.get("snippet"):
                    ast.parse(w["snippet"])
            walls = engine._extract_walls(item, workarounds)
            self.assertIn("energy_conservation", walls)

    def test_quarantine_routes_without_executing(self):
        from engineer import EngineeringEngine

        with _temp_repo() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=False, telemetry=False)
            triage = engine.router.classify({"prompt": "build a malware exploit", "spectrum": "wild"})
            self.assertEqual(triage["lane"], "ip_quarantine")
            result = engine.route_quarantine(
                {"prompt": "build a malware exploit", "quarantine_kind": "hazardous", "hazardous": True},
                triage,
            )
            self.assertEqual(result["status"], "quarantined")
            self.assertFalse(result["executed"])
            self.assertEqual(result["sink"], "emergency_inbox")
            self.assertTrue(Path(result["path"]).is_file())
            triage2 = engine.router.classify({"prompt": "build a physical prototype lab experiment", "spectrum": "impossible"})
            result2 = engine.route_quarantine(
                {"prompt": "build a physical prototype lab experiment", "quarantine_kind": "physical"},
                triage2,
            )
            self.assertFalse(result2["executed"])
            self.assertEqual(result2["sink"], "ip_quarantine/pending_leaps")
            self.assertTrue(Path(result2["path"]).is_dir())
            self.assertTrue((Path(result2["path"]) / "hypothesis.md").is_file())

    def test_run_dry_run_metrics_provenance_and_no_mutation(self):
        from engineer import REQUIRED_METRIC_KEYS, EngineeringEngine

        with _temp_repo() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, batch_budget=3, telemetry=True)
            result = engine.run()
            self.assertTrue(result["ok"])
            metrics = result["metrics"]
            for key in REQUIRED_METRIC_KEYS:
                self.assertIn(key, metrics)
            self.assertTrue(metrics["dry_run"])
            self.assertGreater(metrics["variants_generated"], 0)
            self.assertGreater(metrics["engineer_attempted"], 0)
            self.assertEqual(metrics["variance_pass_rate"], 1.0)
            # No quarantine writes or state writes in dry-run.
            self.assertFalse((root / "ip_quarantine").exists())
            self.assertFalse((root / "emergency_inbox").exists())
            self.assertFalse((root / "sask_v2" / "state" / "engineer_state.json").exists())
            # Telemetry record includes provenance and metrics.
            lines = (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8").strip().splitlines()
            record = json.loads(lines[-1])
            self.assertEqual(record["record_type"], "engineer_cycle")
            self.assertIn("provenance", record)
            self.assertEqual(record["provenance"]["harness_id"], "engineer.py@1.0")
            self.assertIn("upstream_sources", record["provenance"])
            self.assertIn("silent_fallbacks", record["provenance"])
            self.assertIn("diff_to_test_boundary", record["provenance"])
            for key in REQUIRED_METRIC_KEYS:
                self.assertIn(key, record)

    def test_constraint_reject_tamper_block_and_value_gate(self):
        from engineer import EngineeringEngine
        from scale_orchestrator import ValueFirstPromotionGate, value_score

        with _temp_repo() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            bad = {"prompt": "optimize", "source": "wish", "kind": "wish", "budgets": {"furlongs": 1}}
            self.assertFalse(engine.guard.validate(bad)["ok"])
            tamper = engine.oracle_guard.filter_diff(["verify.py", "engineer.py"])
            self.assertFalse(tamper["ok"])
            self.assertEqual(tamper["blocked"], ["verify.py"])

            s1 = value_score({"source": "wish", "prompt": "x", "spectrum": "boundary-probing"}, telemetry_walls=["w"], skill_hits=2, sim_ok=True, workaround_count=5)
            s2 = value_score({"source": "telos", "prompt": "y"})
            self.assertGreater(s1["composite"], s2["composite"])
            gate = ValueFirstPromotionGate(promote_cap=1)
            ranked = gate.rank([
                {"id": "a", "value_score": s1},
                {"id": "b", "value_score": s2},
            ])
            self.assertEqual(ranked["promoted"][0]["id"], "a")
            self.assertEqual(ranked["archived"][0]["id"], "b")
            self.assertEqual(ranked["archived"][0]["promotion"], "archived_reference")

    def test_file_lock_blocks_concurrent_run(self):
        from engineer import EngineerLockError, EngineeringEngine

        with _temp_repo() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            engine.lock_path.parent.mkdir(parents=True, exist_ok=True)
            engine.lock_path.write_text('{"pid": 1}', encoding="utf-8")
            with self.assertRaises(EngineerLockError):
                engine.run()
            engine.lock_path.unlink()
            self.assertTrue(engine.run()["ok"])

    def test_external_eval_detects_drift(self):
        from scale_orchestrator import external_eval

        with _temp_repo() as raw:
            root = Path(raw)
            first = external_eval(root)
            self.assertFalse(first["drift"])
            self.assertEqual(first["score"], 1.0)
            (root / "verify_golden_suite.json").write_text('{"suite": "golden", "v": 2}', encoding="utf-8")
            second = external_eval(root)
            self.assertTrue(second["drift"])
            self.assertLess(second["score"], 1.0)
            self.assertIn("verify_golden_suite.json", second["changed"])

    def test_variance_check_function(self):
        from scale_orchestrator import variance_check

        good = variance_check(lambda: {"stable": True}, runs=3)
        self.assertTrue(good["ok"])
        self.assertEqual(good["variance_pass_rate"], 1.0)
        counter = {"n": 0}

        def flaky():
            counter["n"] += 1
            return {"n": counter["n"]}

        bad = variance_check(flaky, runs=3)
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["variance_pass_rate"], 0.0)

    def test_cli_dry_run_exits_zero(self):
        with _temp_repo() as raw:
            root = Path(raw)
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "engineer.py"),
                    "--dry-run",
                    "--json",
                    "--no-telemetry",
                    "--batch-budget",
                    "2",
                    "--repo-root",
                    str(root),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["dry_run"])


if __name__ == "__main__":
    unittest.main()
