"""Tests for gap detection, synthesis, and registration gating."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import solver_factory
import solver_registry


def _fake_snapshot(required, covered):
    return {
        "domain_variant_coverage": {
            "required": [list(p) for p in required],
            "covered": [list(p) for p in covered],
            "ratio": 0.0,
        }
    }


class TestSolverFactory(unittest.TestCase):
    def setUp(self) -> None:
        solver_registry.clear_custom_backends()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        solver_registry.clear_custom_backends()
        self.tmp.cleanup()

    def test_detect_logs_dedupes_and_synthesizes_gap(self) -> None:
        snap = _fake_snapshot(
            [("logic", "smt_lia"), ("algebra", "exact_symbolic")],
            [("algebra", "exact_symbolic")],
        )
        with mock.patch.object(solver_factory.solver_registry, "snapshot", return_value=snap):
            first = solver_factory.detect_gaps(
                repo_root=self.root, synthesize=True, registry_snapshot=snap
            )
            second = solver_factory.detect_gaps(
                repo_root=self.root, synthesize=True, registry_snapshot=snap
            )
        self.assertEqual(first["gaps_detected"], 1)
        self.assertEqual(first["gaps_added"], 1)
        self.assertEqual(first["registered_count"], 1)
        self.assertFalse(solver_factory.load_gaps(self.root)["gaps"][0]["synthesized"] is False)
        gaps = solver_factory.load_gaps(self.root)["gaps"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["detections"], 2)
        self.assertEqual(second["gaps_added"], 0)
        mod = self.root / "solvers" / "custom" / (first["synthesized"][0]["name"] + ".py")
        self.assertTrue(mod.is_file())
        self.assertTrue((self.root / "solvers" / "__init__.py").is_file())

    def test_gate_failure_does_not_register(self) -> None:
        result = solver_factory.synthesize_for_gap(
            "logic",
            "smt_lia",
            repo_root=self.root,
            check_runner=lambda path: {
                "positive": True,
                "counterexample": False,
                "cross_check": True,
            },
        )
        self.assertFalse(result["registered"])
        self.assertFalse(result["gate"]["passed"])
        names = [e["name"] for e in solver_registry.registry_entries()]
        self.assertNotIn(result["name"], names)

    def test_factory_never_touches_holdout_suite(self) -> None:
        holdout = self.root / "verify_holdout_suite.json"
        original = '{"frozen": true, "cases": [1, 2, 3]}'
        holdout.write_text(original, encoding="utf-8")
        snap = _fake_snapshot([("logic", "smt_lia")], [])
        with mock.patch.object(solver_factory.solver_registry, "snapshot", return_value=snap):
            solver_factory.detect_gaps(
                repo_root=self.root, synthesize=True, registry_snapshot=snap
            )
        self.assertEqual(holdout.read_text(encoding="utf-8"), original)

    def test_gap_log_is_capped(self) -> None:
        gaps = [
            {"domain": "d%d" % i, "variant": "v", "reason": "uncovered"}
            for i in range(10)
        ]
        logged = solver_factory.record_gaps(gaps, repo_root=self.root, cap=3)
        self.assertEqual(logged["total"], 3)
        payload = json.loads((self.root / "state" / "solver_gaps.json").read_text("utf-8"))
        self.assertEqual(payload["capped"], 3)
        self.assertEqual(len(payload["gaps"]), 3)


if __name__ == "__main__":
    unittest.main()
