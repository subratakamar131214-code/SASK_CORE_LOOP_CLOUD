"""Integration: sim_world + fiction-to-engineering across telos, mutate, core."""

from __future__ import annotations

import hashlib
import logging
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import science_mcp
from compiler import PROV_SIM
from core import (
    _ENGINEERING_AVAILABLE,
    _SIM_WORLD_AVAILABLE,
    AutomationKernel,
)
from mutate import EngineeringMethodSearch
from telos_v2 import EpistemicCuriosityEngine

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
PHYSICAL_CONCEPT = "build a perpetual motion machine prototype"
NEUTRAL_CONCEPT = "optimize a sorting algorithm for latency"


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TelosBridgeTest(unittest.TestCase):
    def test_tick_exposes_sim_probe_and_engineering(self):
        engine = EpistemicCuriosityEngine(seed=17)
        tick = engine.tick(telemetry={"fitness": 0.42}, generate=2, propose_limit=1)
        probe = tick["sim_probe"]
        self.assertTrue(probe["available"])
        self.assertEqual(probe["engine"], "sim_world")
        self.assertEqual(probe["provenance"], PROV_SIM)
        self.assertFalse(probe["claims_physical_reality"])
        self.assertEqual(probe["failure_count"], 0)
        engineering = tick["engineering"]
        self.assertTrue(engineering["available"])
        self.assertGreaterEqual(engineering["method_count"], 3)
        self.assertTrue(engineering["plan_digest"])
        telemetry = engine.get_telemetry()
        self.assertTrue(telemetry["sim_world_available"])
        self.assertTrue(telemetry["engineering_available"])
        self.assertGreaterEqual(telemetry["sim_runs"], 1)
        self.assertGreaterEqual(telemetry["engineering_plans"], 1)

    def test_identical_seeds_replay_identically(self):
        def run_once():
            engine = EpistemicCuriosityEngine(seed=99)
            tick = engine.tick(telemetry={"fitness": 0.3}, generate=2, propose_limit=1)
            return tick["sim_probe"], tick["engineering"]

        first_probe, first_engine = run_once()
        second_probe, second_engine = run_once()
        self.assertEqual(
            first_probe["trajectory_digest"], second_probe["trajectory_digest"]
        )
        self.assertEqual(first_engine["plan_digest"], second_engine["plan_digest"])

    def test_analyze_concept_include_plan(self):
        engine = EpistemicCuriosityEngine(seed=5)
        summary = engine.analyze_concept(PHYSICAL_CONCEPT)
        self.assertNotIn("plan", summary)
        self.assertTrue(summary["quarantine_required"])
        full = engine.analyze_concept(PHYSICAL_CONCEPT, include_plan=True)
        self.assertIn("plan", full)
        self.assertEqual(full["plan"]["plan_digest"], summary["plan_digest"])


class MutateFacadeTest(unittest.TestCase):
    def test_analyze_and_verify_runs_sim_checks(self):
        plan = EngineeringMethodSearch.analyze_and_verify(NEUTRAL_CONCEPT)
        self.assertTrue(plan["sim_ok"])
        self.assertEqual(
            len(plan["sim_verifications"]), len(plan["methods"])
        )
        for check in plan["sim_verifications"]:
            self.assertTrue(check["ok"])
            self.assertEqual(check["provenance"], PROV_SIM)
            self.assertFalse(check["claims_physical_reality"])
            self.assertEqual(check["digest"], check["replay_digest"])

    def test_gate_and_route_physical_vs_neutral(self):
        verify_before = sha256_file(REPO_ROOT / "verify.py")
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            physical = EngineeringMethodSearch.analyze(PHYSICAL_CONCEPT)
            routed = EngineeringMethodSearch.gate_and_route(
                physical, root=root, now=FIXED_NOW
            )
            self.assertEqual(routed["status"], "packaged")
            self.assertEqual(routed["kind"], "physical")
            pending = root / "ip_quarantine" / "pending_leaps"
            self.assertTrue(pending.exists())
            self.assertEqual(len(list(pending.iterdir())), 1)

            neutral = EngineeringMethodSearch.analyze(NEUTRAL_CONCEPT)
            noop = EngineeringMethodSearch.gate_and_route(
                neutral, root=root, now=FIXED_NOW
            )
            self.assertEqual(noop["status"], "not_required")
        self.assertEqual(verify_before, sha256_file(REPO_ROOT / "verify.py"))


class CoreIntegrationTest(unittest.TestCase):
    def setUp(self):
        logging.disable(logging.CRITICAL)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.kernel = AutomationKernel(
            workspace_root=self.root, extensions_enabled=True
        )

    def tearDown(self):
        logging.disable(logging.NOTSET)
        self._tmp.cleanup()

    def test_optional_flags_are_live(self):
        self.assertTrue(_SIM_WORLD_AVAILABLE)
        self.assertTrue(_ENGINEERING_AVAILABLE)

    def test_compiler_registered_as_science_extension(self):
        self.assertIsNotNone(self.kernel.curiosity)
        self.assertIsNotNone(self.kernel.curiosity.engineering_compiler)
        snapshot = science_mcp.get_extension_snapshot()
        self.assertIn("fiction_to_engineering", snapshot)
        self.assertEqual(
            snapshot["fiction_to_engineering"].get("engine"),
            "fiction_to_engineering",
        )

    def test_route_engineering_leap_quarantines_and_keeps_gate_sealed(self):
        verify_before = sha256_file(REPO_ROOT / "verify.py")
        summary = self.kernel.curiosity.analyze_concept(
            PHYSICAL_CONCEPT, include_plan=True
        )
        summary.pop("plan", None)
        leap = self.kernel._route_engineering_leap(summary)
        self.assertEqual(leap["status"], "packaged")
        self.assertEqual(leap["kind"], "physical")
        pending = self.root / "ip_quarantine" / "pending_leaps"
        self.assertTrue(pending.exists())
        self.assertEqual(len(list(pending.iterdir())), 1)
        self.assertEqual(verify_before, sha256_file(REPO_ROOT / "verify.py"))

    def test_neutral_summary_not_routed(self):
        summary = self.kernel.curiosity.analyze_concept(NEUTRAL_CONCEPT)
        self.assertIsNone(self.kernel._route_engineering_leap(summary))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
