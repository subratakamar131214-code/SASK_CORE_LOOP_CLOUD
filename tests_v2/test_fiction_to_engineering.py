"""Fiction-to-engineering compiler: goals, constraints, methods, quarantine."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from compiler import (
    DISCLAIMER,
    PROV_ENGINEERING,
    PROV_FORMAL,
    PROV_METHOD,
    PROV_REAL,
    PROV_SIM,
    FictionToEngineeringCompiler,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
ALLOWED_CHECK_PROVENANCE = {PROV_REAL, PROV_FORMAL, PROV_SIM, PROV_ENGINEERING}
FORBIDDEN_TOKENS = ("api_key", "apikey", "secret", "password", "bearer ", "token=")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class GoalAndConstraintTest(unittest.TestCase):
    def setUp(self):
        self.compiler = FictionToEngineeringCompiler()

    def test_functional_goal_and_causality(self):
        plan = self.compiler.analyze("teleportation to Mars via a portal")
        self.assertEqual(plan["domain"], "transport")
        self.assertGreaterEqual(len(plan["functional_goal"]), 20)
        ids = {row["id"] for row in plan["constraints"]}
        self.assertIn("causality", ids)
        self.assertIn("information_speed_limit", ids)
        self.assertIn("energy_conservation", ids)

    def test_perpetual_motion_hits_thermodynamics(self):
        plan = self.compiler.analyze("build a perpetual motion machine prototype")
        self.assertEqual(plan["domain"], "energy")
        rows = {row["id"]: row for row in plan["constraints"]}
        self.assertIn("second_law_thermodynamics", rows)
        self.assertEqual(rows["second_law_thermodynamics"]["provenance"], PROV_REAL)
        # Explicit physical language raises a hardware envelope constraint.
        self.assertIn("hardware_envelope", rows)

    def test_budgets_are_reflected_and_bounded(self):
        plan = self.compiler.analyze(
            "optimize a solver",
            budgets={"compute_seconds": 5, "memory_mb": 64, "latency_ms": 100},
        )
        rows = {row["id"]: row for row in plan["constraints"]}
        self.assertEqual(rows["finite_compute_budget"]["bound"]["compute_seconds"], 5.0)
        self.assertEqual(rows["finite_memory_budget"]["bound"]["memory_mb"], 64.0)
        self.assertEqual(rows["finite_latency_budget"]["bound"]["latency_ms"], 100.0)
        self.assertEqual(plan["budgets"]["compute_seconds"], 5.0)

    def test_empty_concept_rejected(self):
        with self.assertRaises(ValueError):
            self.compiler.analyze("   ")

    def test_constraints_are_falsifiable(self):
        plan = self.compiler.analyze("faster-than-light travel")
        for row in plan["constraints"]:
            self.assertTrue(row["falsifiable"])
            self.assertIn(row["provenance"], {PROV_REAL, PROV_FORMAL, PROV_ENGINEERING})
            self.assertTrue(row["check"])


class MethodSynthesisTest(unittest.TestCase):
    def setUp(self):
        self.compiler = FictionToEngineeringCompiler()

    def test_multiple_distinct_ranked_methods(self):
        plan = self.compiler.analyze("time travel to replay a broken experiment")
        methods = plan["methods"]
        self.assertGreaterEqual(len(methods), 3)
        kinds = [m["kind"] for m in methods]
        self.assertEqual(len(kinds), len(set(kinds)), "methods must be distinct")
        composites = [m["composite"] for m in methods]
        self.assertEqual(composites, sorted(composites, reverse=True))
        self.assertEqual(plan["recommended"], methods[0]["id"])

    def test_method_and_check_provenance(self):
        plan = self.compiler.analyze("teleportation to Mars via a portal")
        for method in plan["methods"]:
            self.assertEqual(method["provenance"], PROV_METHOD)
            self.assertTrue(method["verification"])
            for check in method["verification"]:
                self.assertIn(check["provenance"], ALLOWED_CHECK_PROVENANCE)
                self.assertTrue(check["pass_condition"])
                self.assertTrue(check["falsification"])
            # Every method carries a deterministic software simulation check.
            self.assertEqual(method["sim_check"]["provenance"], PROV_SIM)
            self.assertEqual(method["sim_check"]["mode"], "software_simulation")

    def test_simulation_method_uses_sim_rule_checks_only(self):
        plan = self.compiler.analyze("generate a deterministic replay of a system")
        sim = next(m for m in plan["methods"] if m["kind"] == "simulation")
        provenances = {c["provenance"] for c in sim["verification"]}
        self.assertEqual(provenances, {PROV_SIM})

    def test_deterministic_plans(self):
        first = self.compiler.analyze("teleportation to Mars via a portal")
        second = self.compiler.analyze("teleportation to Mars via a portal")
        self.assertEqual(first["plan_digest"], second["plan_digest"])
        other = self.compiler.analyze("replicator for matter synthesis")
        self.assertNotEqual(first["plan_digest"], other["plan_digest"])

    def test_disclaimer_present(self):
        plan = self.compiler.analyze("invisibility cloak")
        self.assertEqual(plan["disclaimer"], DISCLAIMER)


class QuarantineRoutingTest(unittest.TestCase):
    def setUp(self):
        self.compiler = FictionToEngineeringCompiler()
        self.verify_hash = sha256_file(REPO_ROOT / "verify.py")

    def tearDown(self):
        # The compiler must never mutate the locked verification gate.
        self.assertEqual(self.verify_hash, sha256_file(REPO_ROOT / "verify.py"))

    def _pending_dirs(self, root: Path):
        pending = root / "ip_quarantine" / "pending_leaps"
        return sorted(pending.iterdir()) if pending.exists() else []

    def test_physical_plan_is_quarantined(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            plan = self.compiler.compile(
                "build a perpetual motion machine prototype",
                root=root,
                now=FIXED_NOW,
            )
            self.assertTrue(plan["quarantine_required"])
            self.assertEqual(plan["quarantine_kind"], "physical")
            route = plan["quarantine"]
            self.assertEqual(route["status"], "packaged")
            self.assertEqual(route["kind"], "physical")
            folders = self._pending_dirs(root)
            self.assertEqual(len(folders), 1)
            files = sorted(p.name for p in folders[0].iterdir())
            self.assertIn("hypothesis.md", files)
            self.assertIn("falsification.md", files)
            self.assertIn("protocol.md", files)
            self.assertIn("alert.json", files)
            for path in folders[0].iterdir():
                text = path.read_text(encoding="utf-8").lower()
                for token in FORBIDDEN_TOKENS:
                    self.assertNotIn(token, text)

    def test_rubric_plan_is_quarantined(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            plan = self.compiler.compile(
                "redefine the evaluation criterion for the benchmark",
                root=root,
                now=FIXED_NOW,
            )
            self.assertTrue(plan["quarantine_required"])
            self.assertEqual(plan["quarantine_kind"], "rubric_redefinition")
            self.assertEqual(plan["quarantine"]["status"], "packaged")
            self.assertEqual(plan["quarantine"]["kind"], "rubric_redefinition")
            self.assertEqual(len(self._pending_dirs(root)), 1)

    def test_neutral_plan_not_quarantined(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            plan = self.compiler.compile(
                "optimize a sorting algorithm for latency",
                root=root,
                now=FIXED_NOW,
            )
            self.assertFalse(plan["quarantine_required"])
            self.assertIsNone(plan["quarantine_kind"])
            self.assertNotIn("quarantine", plan)
            self.assertEqual(self._pending_dirs(root), [])

    def test_route_plan_noop_without_requirement(self):
        plan = self.compiler.analyze("optimize a sorting algorithm")
        with tempfile.TemporaryDirectory() as raw:
            result = self.compiler.route_plan(plan, root=Path(raw), now=FIXED_NOW)
            self.assertEqual(result["status"], "not_required")

    def test_route_increments_counter(self):
        with tempfile.TemporaryDirectory() as raw:
            self.compiler.compile(
                "build a perpetual motion machine prototype",
                root=Path(raw),
                now=FIXED_NOW,
            )
            telemetry = self.compiler.get_telemetry()
            self.assertEqual(telemetry["quarantined"], 1)
            self.assertGreaterEqual(telemetry["compiled"], 1)
            self.assertEqual(telemetry["provenance"]["simulation"], PROV_SIM)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
