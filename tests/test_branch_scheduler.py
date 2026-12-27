"""Tests for the bounded multi-axis branch scheduler and lookahead rescue."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import branch_scheduler as bs


def _candidate(domain="logic", variant="smt_lia", backend="stdlib_exact", strategy="canonical",
               tightness="medium", tier="low", payload=None):
    key = f"{domain}|{variant}|{backend}|{strategy}|{tightness}|{tier}|{payload}"
    return {
        "key": key,
        "features": bs.make_feature_vector(
            domain=domain,
            variant=variant,
            backend=backend,
            rewrite_strategy=strategy,
            constraint_tightness=tightness,
            cost_tier=tier,
        ),
        "payload": payload,
    }


class TestBranchScheduler(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_select_candidates_enforces_axis_budgets_and_quotas(self) -> None:
        candidates = []
        for i in range(6):
            candidates.append(
                _candidate(domain="logic", variant=f"v{i}", backend="stdlib_exact", payload=i)
            )
        candidates.append(_candidate(domain="algebra", variant="v0", backend="stdlib_exact", payload="a"))
        cfg = {
            "max_branches": 10,
            "axis_budgets": {"domain": 2, "variant": 6, "backend": 6},
            "diversity_quotas": {"domain": 2, "variant": 2},
        }
        selected = bs.select_candidates(candidates, cfg)
        domains = [c["features"]["domain"] for c in selected]
        self.assertLessEqual(domains.count("logic"), 2)
        self.assertIn("algebra", domains)
        # dedupe
        dup = bs.select_candidates([candidates[0], dict(candidates[0])], cfg)
        self.assertEqual(len(dup), 1)

    def test_evaluate_prunes_refuted_holds_narrow_and_gates_promotion(self) -> None:
        scheduler = bs.BranchScheduler(
            repo_root=self.root,
            config={"lookahead_steps": 2, "max_workers": 2},
        )

        def evaluator(candidate):
            tag = candidate["payload"]
            if tag == "good":
                return {"status": "passed", "verify_ok": True, "devil_ok": True, "egraph_ok": True}
            if tag == "refuted":
                return {"status": "refuted", "reason": "axiom_conflict"}
            if tag == "narrow":
                return {"status": "narrow", "reason": "needs_repair"}
            if tag == "quarantined":
                return {"status": "passed", "verify_ok": True, "devil_ok": True, "egraph_ok": True}
            if tag == "gatefail":
                return {"status": "passed", "verify_ok": False, "devil_ok": True, "egraph_ok": True}
            return {}

        candidates = [
            _candidate(payload="good"),
            _candidate(payload="refuted", strategy="alt"),
            _candidate(payload="narrow", strategy="narrow"),
            _candidate(payload="quarantined", backend="rattle_adapter", strategy="q"),
            _candidate(payload="gatefail", strategy="g"),
        ]
        result = scheduler.evaluate(candidates, evaluator)
        run = result["run"]
        self.assertEqual(len(run["promoted"]), 1)
        self.assertEqual(run["promoted"][0]["payload"], "good")
        self.assertEqual(run["branches_pruned"], 3)  # refuted + quarantined + gatefail
        self.assertEqual(len(run["held"]), 1)
        self.assertEqual(run["held"][0]["payload"], "narrow")
        self.assertTrue(
            any("backend_not_promotable" in str(item.get("last_result")) for item in run["pruned"])
        )
        self.assertTrue((self.root / "state" / "lookahead_branches.json").is_file())
        leftovers = list((self.root / "state").glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_lookahead_rescue_and_archive(self) -> None:
        scheduler = bs.BranchScheduler(repo_root=self.root, config={"lookahead_steps": 1})
        candidates = [
            _candidate(payload="narrow1", strategy="s1"),
            _candidate(payload="narrow2", strategy="s2"),
        ]

        def first(candidate):
            return {"status": "narrow"}

        scheduler.evaluate(candidates, first)
        state = scheduler.load_state()
        self.assertEqual(len(state["branches"]), 2)

        def second(candidate):
            if candidate["payload"] == "narrow1":
                return {"status": "passed", "verify_ok": True, "devil_ok": True, "egraph_ok": True}
            return {"status": "narrow"}

        summary = scheduler.step_lookahead(second)
        run = summary["run"]
        self.assertEqual(len(run["rescued"]), 1)
        self.assertEqual(run["rescued"][0]["key"], candidates[0]["key"])
        self.assertEqual(len(run["archived"]), 1)
        self.assertEqual(run["archived"][0]["key"], candidates[1]["key"])
        self.assertEqual(summary["held_count"], 0)
        self.assertEqual(summary["totals"]["branches_rescued_lookahead"], 1)
        self.assertEqual(summary["totals"]["branches_archived"], 1)

    def test_counterexamples_repaired_and_axiom_violations_counted(self) -> None:
        scheduler = bs.BranchScheduler(repo_root=self.root)

        def evaluator(candidate):
            if candidate["payload"] == "repaired":
                return {"status": "passed", "verify_ok": True, "devil_ok": True, "egraph_ok": True, "counterexample_repaired": True}
            return {"status": "axiom_violation"}

        result = scheduler.evaluate(
            [_candidate(payload="repaired"), _candidate(payload="bad", strategy="x")],
            evaluator,
        )
        self.assertEqual(result["run"]["counterexamples_repaired"], 1)
        self.assertEqual(result["run"]["axiom_violations"], 1)
        self.assertEqual(len(result["run"]["promoted"]), 1)
        self.assertEqual(result["run"]["branches_pruned"], 1)

    def test_bounded_workers_limits(self) -> None:
        self.assertGreaterEqual(bs.bounded_workers({"max_workers": 64}), 1)
        self.assertLessEqual(bs.bounded_workers({"max_workers": 64, "max_memory_mb": 128}), 1)


if __name__ == "__main__":
    unittest.main()
