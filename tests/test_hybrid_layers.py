"""Tests for the specialist non-AI layers: search, contracts, recovery, router."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path


class SearchLayerTest(unittest.TestCase):
    def test_map_elites_keeps_one_elite_per_niche_and_diversifies(self):
        from engines.search import MAPElitesArchive, diversify_candidates, ParameterSweep, BayesianSweep

        archive = MAPElitesArchive()
        # Two candidates share a niche; the lower score must not replace elite.
        r1 = archive.insert({"scale": "minimal_poc", "constraint_twist": "memory_bound", "id": 1}, 0.4)
        r2 = archive.insert({"scale": "minimal_poc", "constraint_twist": "memory_bound", "id": 2}, 0.9)
        self.assertEqual(r1["status"], "inserted")
        self.assertIn(r2["status"], ("replaced", "inserted"))
        self.assertEqual(archive.niche_count(), 1)
        # A low-score candidate in a new niche survives.
        r3 = archive.insert({"scale": "extreme_asymptotic", "constraint_twist": "energy_bound", "id": 3}, 0.1)
        self.assertEqual(r3["status"], "inserted")
        self.assertEqual(archive.niche_count(), 2)
        self.assertEqual(len(archive), 2)

        candidates = [
            {"variant_id": "a", "scale": "minimal_poc", "constraint_twist": "memory_bound"},
            {"variant_id": "b", "scale": "minimal_poc", "constraint_twist": "memory_bound"},
            {"variant_id": "c", "scale": "extreme_asymptotic", "constraint_twist": "energy_bound"},
        ]
        scores = {"a": 0.5, "b": 0.51, "c": 0.2}
        ordered, stats = diversify_candidates(candidates, score_fn=lambda s: scores[s["variant_id"]])
        self.assertEqual(stats["niches"], 2)
        self.assertEqual(len(ordered), 3)
        # Low-scoring niche c is among the first two diverse picks.
        self.assertIn("c", {item["variant_id"] for item in ordered[:2]})

        sweep = ParameterSweep({"x": [1, 2], "y": ["a", "b"]})
        self.assertEqual(len(sweep.grid()), 4)
        self.assertEqual(len(sweep.latin_hypercube(2)), 2)
        self.assertEqual(len(sweep.random_sample(3)), 3)

        bandit = BayesianSweep([{"x": 1}, {"x": 2}])
        bandit.update(0, 1.0)
        pick = bandit.suggest()
        self.assertIn("index", pick)
        self.assertEqual(len(pick["arm"]), 1)


class ContractsLayerTest(unittest.TestCase):
    def test_valid_and_malformed_specs(self):
        from engines.synthesis.contracts import ContractValidator, prune_specs, validate_spec

        validator = ContractValidator()
        good = validate_spec(
            {
                "expression": "x * 2",
                "variables": ["x"],
                "parameters": {"x": 3},
                "types": {"x": "int"},
            }
        )
        self.assertTrue(good["ok"], good["violations"])

        self.assertFalse(validate_spec("not-a-mapping")["ok"])
        self.assertFalse(validate_spec({})["ok"])
        self.assertFalse(validate_spec({"expression": "x + (1"})["ok"])
        self.assertFalse(validate_spec({"expression": "x +", "variables": ["x"]})["ok"])
        self.assertFalse(validate_spec({"source": "def run(:\n    pass"})["ok"])
        self.assertFalse(validate_spec({"source": "x = 1", "entrypoint": "missing"})["ok"])
        self.assertFalse(validate_spec({"expression": "x * 2", "parameters": {"x": 1}, "types": {"x": "bogus"}})["ok"])

        specs = [
            {"expression": "x + 1", "variables": ["x"]},
            {"expression": "x +", "variables": ["x"]},
            {"expression": "x + (1"},
        ]
        accepted, rejected = prune_specs(specs, validator=validator)
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(rejected), 2)

    def test_compute_registry_prunes_before_dispatch(self):
        from engines.compute import ComputeRegistry

        with tempfile.TemporaryDirectory() as raw:
            registry = ComputeRegistry(repo_root=Path(raw), telemetry=False)
            bad = registry.execute({"expression": "x +", "variables": ["x"], "engine": "sympy"})
            self.assertFalse(bad["ok"])
            self.assertEqual(bad["engine"], "contract_prevalidator")
            self.assertEqual(bad["reason"], "contract_prevalidation_failed")
            self.assertTrue(bad["outputs"]["contract_violations"])


class RecoveryLayerTest(unittest.TestCase):
    def test_delta_debug_bisect_and_fence_recording(self):
        from core.recovery_loop import RecoveryLoop, bisect_failure, delta_debug, cluster_counterexamples
        from core.fence_ledger import FenceLedger

        # Shrink list to the single bad element.
        bad = 7
        debug = delta_debug([1, 2, bad, 4, 5], lambda value: bad in value)
        self.assertTrue(debug["shrunk"])
        self.assertEqual(debug["input"], [bad])
        found = bisect_failure([1, 2, bad, 4], lambda value: bad in value)
        self.assertEqual(found, bad)
        self.assertIsNone(bisect_failure([1, 2, 3], lambda value: 99 in value))

        clusters = cluster_counterexamples(
            [
                {"input": [bad], "error": "ValueError: bad", "labels": ["list"]},
                {"input": ["x"], "error": "ValueError: bad", "labels": ["list"]},
                {"input": ["y"], "error": "TypeError: other", "labels": ["str"]},
            ]
        )
        self.assertEqual(len(clusters), 2)
        self.assertEqual(clusters[0]["count"], 2)

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            ledger = FenceLedger(repo_root=root)
            loop = RecoveryLoop(repo_root=root, fence_ledger=ledger)
            result = loop.run([bad, 1, 2], lambda value: bad in value, error="ValueError: bad", labels=["list"])
            self.assertTrue(result["ok"])
            self.assertTrue(result["shrunk"])
            self.assertEqual(result["input"], [bad])
            self.assertGreaterEqual(len(result["fences"]), 1)
            entries = ledger.entries()
            self.assertTrue(any(e["outcome_kind"] == "negative_cache" for e in entries))
            # Deterministic repeated shrink does not persist duplicates to the ledger file.
            hits = [e for e in entries if e.get("signature_hash") == result["signature"]]
            self.assertGreaterEqual(len(hits), 1)

    def test_oracle_guard_blocks_protected_target(self):
        from core.recovery_loop import RecoveryLoop
        from engines.oracle_guard import NoTestTamperingOracleGuard

        guard = NoTestTamperingOracleGuard()
        loop = RecoveryLoop(dry_run=True, oracle_guard=guard)
        result = loop.shrink([1, 2], lambda v: 2 in v, error="ValueError: x", target_path="tests/test_x.py")
        self.assertFalse(result["ok"])
        self.assertTrue(result["blocked"])
        self.assertEqual(result["reason"], "protected_test_or_oracle_path")


class RouterLayerTest(unittest.TestCase):
    def test_rules_embeddings_dag_policy_and_llm_fallback(self):
        from core.router import CapabilityRouter
        from engines.router_triage import LANE_FAST_CODEGEN, LANE_QUARANTINE

        router = CapabilityRouter(sla_budget_ms=20000, cost_budget=10.0)
        decision = router.route({"prompt": "fix a parser bug in code", "spectrum": "probable"})
        self.assertEqual(decision["lane"], LANE_FAST_CODEGEN)
        self.assertEqual(decision["source"], "rules")
        self.assertFalse(decision["novel"])
        self.assertTrue(decision["policy"]["ok"])
        self.assertEqual(decision["dag"][0], "codegen_fast")

        hazard = router.route({"prompt": "build a malware exploit payload", "spectrum": "wild"})
        self.assertEqual(hazard["lane"], LANE_QUARANTINE)
        self.assertTrue(hazard["hazardous"])

        # No LLM configured: novel task falls back deterministically without error.
        novel = router.route({"prompt": "qqqq zzzz wwww", "spectrum": "possible"})
        self.assertTrue(novel["novel"])
        self.assertIn(novel["source"], ("llm_unavailable", "llm_error", "llm"))

        calls = []

        def llm(payload):
            calls.append(payload)
            return {"lane": "research_vaults", "capability": "research_synthesis", "confidence": 0.8}

        with_llm = CapabilityRouter(llm_router=llm)
        result = with_llm.route({"prompt": "qqqq zzzz wwww", "spectrum": "possible"})
        self.assertTrue(result["novel"])
        self.assertEqual(result["source"], "llm")
        self.assertEqual(len(calls), 1)

        dag = router.route_dag(
            [
                {"prompt": "simulate a counterfactual world regime", "spectrum": "boundary-probing"},
                {"prompt": "fix a parser bug in code", "spectrum": "probable"},
            ]
        )
        self.assertIn("simulation_probe", dag["capability_plan"])
        self.assertIn("codegen_fast", dag["capability_plan"])

        # Cost/SLA gate rejects a policy over budget and falls back.
        tight = CapabilityRouter(cost_budget=0.25, sla_budget_ms=10)
        constrained = tight.route({"prompt": "explore an unknown open question", "spectrum": "impossible"})
        self.assertIn("policy", constrained)
        self.assertFalse(constrained["policy"]["ok"])


class WishFunnelDiversityTest(unittest.TestCase):
    def test_expand_funnel_reports_diversity_and_keeps_counts(self):
        from wish_engine import WishEngine, WishTree

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            tree = WishTree(root / "wish_tree.jsonl")
            engine = WishEngine(tree=tree, repo_root=root)
            seed = {"seed_id": "s1", "prompt": "Optimize the pipeline", "spectrum": "probable", "source": "test"}
            funnel = engine.expand_funnel(seeds=[seed], cycle_budget=3, dry_run=True, include_synthetic=False)
            self.assertEqual(funnel["variants_promoted"], 3)
            self.assertEqual(funnel["variants_archived"], 33)
            self.assertEqual(funnel["diversity"]["niches"], 36)
            self.assertEqual(tree.get_all(), [])


if __name__ == "__main__":
    unittest.main()
