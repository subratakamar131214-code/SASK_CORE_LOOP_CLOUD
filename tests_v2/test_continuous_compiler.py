"""Continuous candidate-to-blueprint compiler: cycles, debugging, vault.

Every artifact must stay inside ``ip_quarantine/pending_leaps``; fiction worlds,
simulations, and self-modifications must remain explicitly labelled and never
claim physical reality.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from compiler import (
    BLUEPRINT_STATUS_BLOCKED,
    BLUEPRINT_STATUS_HELD,
    DESIGN_SCOPE,
    NOTEBOOK_NAME,
    PROV_ENGINEERING,
    PROV_FICTION,
    PROV_METHOD,
    PROV_RESEARCH,
    PROV_SELF_MOD,
    QuarantineVault,
    VaultError,
    VAULT_SCHEMA,
    ContinuousEngineeringCompiler,
    create_world,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXED_NOW = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
FORBIDDEN_TOKENS = ("api_key", "apikey", "secret", "password", "bearer ", "token=")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class WorldCreationTest(unittest.TestCase):
    def test_world_is_fiction_and_deterministic(self):
        first = create_world(seed=7, index=0)
        again = create_world(seed=7, index=0)
        self.assertEqual(first, again)
        self.assertEqual(first["provenance"], PROV_FICTION)
        self.assertIs(first["claims_physical_reality"], False)
        self.assertEqual(first["claim_class"], "fictional")
        self.assertEqual(first["origin"], "post_exhaustion_world_creation")
        self.assertTrue(all(law["provenance"] == PROV_FICTION for law in first["laws"]))
        self.assertGreaterEqual(len(first["seed_concept"]), 20)
        self.assertIn("digest", first)

    def test_distinct_seeds_diverge(self):
        a = create_world(seed=1, index=0)
        b = create_world(seed=2, index=0)
        self.assertNotEqual(a["world_id"], b["world_id"])


class VaultGuardTest(unittest.TestCase):
    def test_writes_stay_inside_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = QuarantineVault(tmp)
            path = Path(vault.write_text("cycle_1", "note.md", text="hello"))
            self.assertTrue(path.is_file())
            self.assertTrue(str(path.resolve()).startswith(str(vault.base)))

    def test_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            vault = QuarantineVault(tmp)
            with self.assertRaises(VaultError):
                vault.write_text("..", "..", "escape.txt", text="nope")
            with self.assertRaises(VaultError):
                vault.write_json("..", "escape.json", payload={"x": 1})


class ContinuousCycleTest(unittest.TestCase):
    def _run(self, concepts, cycles, seed=42):
        tmp = tempfile.mkdtemp(prefix="sask_cont_")
        engine = ContinuousEngineeringCompiler(seed=seed)
        result = engine.run_cycles(list(concepts), root=tmp, cycles=cycles, seed=seed, now=FIXED_NOW)
        return Path(tmp), engine, result

    def test_cycle_emits_seven_sections(self):
        root, engine, result = self._run(["teleportation to Mars via a portal"], 1)
        report = result["cycles"][0]
        self.assertEqual(
            set(report["sections"]),
            {
                "1_concept_intake",
                "2_translation_methods",
                "3_candidates_test_debug",
                "4_blueprint_vault",
                "5_improvement_notebook",
                "6_self_evolution",
                "7_post_exhaustion_world",
            },
        )
        self.assertEqual(report["schema"], VAULT_SCHEMA)
        vault_section = report["sections"]["4_blueprint_vault"]
        self.assertEqual(vault_section["status"], BLUEPRINT_STATUS_HELD)
        self.assertTrue(vault_section["held_for_manufacturer"])
        self.assertTrue(vault_section["vault_root"].replace("\\", "/").endswith("ip_quarantine/pending_leaps"))
        self.assertIsNone(report["sections"]["7_post_exhaustion_world"])

    def test_all_files_confined_to_vault(self):
        root, engine, result = self._run(["temperature-stable quantum memory"], 1)
        base = (root / "ip_quarantine" / "pending_leaps").resolve()
        files = [p for p in root.rglob("*") if p.is_file()]
        self.assertGreater(len(files), 0)
        outside = [p for p in files if not str(p.resolve()).startswith(str(base))]
        self.assertEqual(outside, [])

    def test_blueprint_scope_and_status(self):
        root, engine, result = self._run(["teleportation to Mars via a portal"], 1)
        folder = result["cycles"][0]["sections"]["4_blueprint_vault"]["folder"]
        blueprint = json.loads((root / "ip_quarantine" / "pending_leaps" / folder / "blueprint.json").read_text(encoding="utf-8"))
        self.assertEqual(blueprint["design_scope"], DESIGN_SCOPE)
        self.assertEqual(blueprint["manufacturer_handoff"]["no_autonomous_manufacturing"], True)
        self.assertTrue(blueprint["manufacturer_handoff"]["required"])
        self.assertIn("established_physics", blueprint["claim_separation"])
        self.assertIn("research_frontier", blueprint["claim_separation"])

    def test_self_mod_and_notebook_persisted(self):
        root, engine, result = self._run(["teleportation to Mars via a portal"], 1)
        base = root / "ip_quarantine" / "pending_leaps"
        folder = result["cycles"][0]["sections"]["4_blueprint_vault"]["folder"]
        mods_path = base / folder / "self_mod.jsonl"
        self.assertTrue(mods_path.is_file())
        records = [json.loads(line) for line in mods_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertGreater(len(records), 0)
        self.assertTrue(all(record["provenance"] == PROV_SELF_MOD for record in records))
        notebook = base / "notes" / NOTEBOOK_NAME
        self.assertTrue(notebook.is_file())
        self.assertTrue(notebook.suffix == ".md")
        text = notebook.read_text(encoding="utf-8")
        self.assertIn("Cycle 1", text)
        state = json.loads((base / "state.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(state["tolerance_floor"], 1e-9)

    def test_post_exhaustion_world_feedback(self):
        root, engine, result = self._run(["teleportation to Mars via a portal"], 3)
        self.assertEqual(result["cycle_count"], 3)
        self.assertEqual(result["worlds_created"], 2)
        # First cycle uses the supplied concept; later cycles invent worlds.
        self.assertIsNone(result["cycles"][0]["sections"]["7_post_exhaustion_world"])
        for report in result["cycles"][1:]:
            world = report["sections"]["7_post_exhaustion_world"]
            self.assertIsNotNone(world)
            self.assertEqual(world["provenance"], PROV_FICTION)
            self.assertIs(world["claims_physical_reality"], False)
            folder = report["sections"]["4_blueprint_vault"]["folder"]
            world_file = root / "ip_quarantine" / "pending_leaps" / folder / "world.json"
            self.assertTrue(world_file.is_file())

    def test_cycles_are_deterministic(self):
        concepts = ["teleportation to Mars via a portal"]
        _, _, first = self._run(concepts, 2, seed=11)
        _, _, second = self._run(concepts, 2, seed=11)  # distinct root, same seed
        # blueprint/plan digests are path-independent, so they must match.
        for left, right in zip(first["cycles"], second["cycles"]):
            self.assertEqual(left["plan_digest"], right["plan_digest"])
            self.assertEqual(left["blueprint_digest"], right["blueprint_digest"])

    def test_no_secret_material_in_vault(self):
        root, engine, result = self._run(["teleportation to Mars via a portal"], 1)
        base = root / "ip_quarantine" / "pending_leaps"
        for path in base.rglob("*"):
            if not path.is_file() or path.suffix not in (".json", ".jsonl", ".md"):
                continue
            text = path.read_text(encoding="utf-8").lower()
            for token in FORBIDDEN_TOKENS:
                self.assertNotIn(token, text, f"{token} leaked into {path}")

    def test_telemetry_disclaims_physical_reality(self):
        _, engine, _ = self._run(["teleportation to Mars via a portal"], 1)
        telemetry = engine.get_telemetry()
        self.assertIs(telemetry["claims_physical_reality"], False)
        self.assertEqual(telemetry["provenance"]["fiction"], PROV_FICTION)
        self.assertEqual(telemetry["provenance"]["research_frontier"], PROV_RESEARCH)
        self.assertEqual(telemetry["provenance"]["self_mod"], PROV_SELF_MOD)


class DebugPathTest(unittest.TestCase):
    def setUp(self):
        self.engine = ContinuousEngineeringCompiler(seed=0)
        self.plan = self.engine.base.analyze("teleportation to Mars via a portal")

    def _candidate(self, tolerance, budget_scale, seed=0, kind="algorithmic"):
        return {
            "schema": VAULT_SCHEMA,
            "id": "manual-candidate",
            "method_id": "m",
            "kind": kind,
            "approach": "manual",
            "mechanism": "manual mechanism",
            "provenance": PROV_METHOD,
            "claim_class": [PROV_ENGINEERING],
            "parameters": {
                "tolerance": tolerance,
                "budget_scale": budget_scale,
                "iterations": 64,
                "seed": seed,
            },
            "sim_check": {"seed": seed, "steps": 4, "dt": 0.5},
            "verification_ref": [],
            "requires_quarantine": False,
            "status": "candidate",
        }

    def test_tolerance_calibration_flags_research_frontier(self):
        candidate = self._candidate(tolerance=1e-12, budget_scale=1.5, seed=0)
        outcome = self.engine.debug_candidate(candidate, self.plan, max_passes=3)
        self.assertEqual(outcome["status"], "verified")
        actions = [entry["action"] for entry in outcome["log"]]
        self.assertIn("calibrate_tolerance", actions)
        self.assertTrue(outcome["candidate"]["approximation"])
        self.assertIn(PROV_RESEARCH, outcome["candidate"]["claim_class"])

    def test_budget_scale_increased_before_calibration(self):
        candidate = self._candidate(tolerance=1e-12, budget_scale=0.5, seed=0)
        outcome = self.engine.debug_candidate(candidate, self.plan, max_passes=6)
        actions = [entry["action"] for entry in outcome["log"]]
        self.assertIn("increase_budget_scale", actions)

    def test_hard_failure_is_rejected(self):
        candidate = self._candidate(tolerance=1e-3, budget_scale=2.0, seed=0)
        outcome = self.engine.debug_candidate(candidate, self.plan, max_passes=3)
        self.assertEqual(outcome["status"], "rejected")
        self.assertEqual(outcome["log"][0]["action"], "reject")


class BlueprintStatusTest(unittest.TestCase):
    def test_no_verified_blocks_blueprint(self):
        engine = ContinuousEngineeringCompiler(seed=0)
        intake, plan = engine._intake("teleportation to Mars via a portal")
        bad = {
            "schema": VAULT_SCHEMA,
            "id": "bad",
            "kind": "algorithmic",
            "approach": "x",
            "mechanism": "y",
            "claim_class": [PROV_ENGINEERING],
            "parameters": {"tolerance": 1e-3, "budget_scale": 2.0, "iterations": 64, "seed": 0},
            "sim_check": {"seed": 0, "steps": 4, "dt": 0.5},
            "requires_quarantine": False,
        }
        outcome = engine.debug_candidate(bad, plan, max_passes=1)
        blueprint = engine.make_blueprint(plan, intake, [outcome], 0, now=FIXED_NOW)
        self.assertEqual(outcome["status"], "rejected")
        self.assertEqual(blueprint["status"], BLUEPRINT_STATUS_BLOCKED)


class ImmutableGuardTest(unittest.TestCase):
    def test_verify_py_untouched(self):
        target = REPO_ROOT / "verify.py"
        before = sha256_file(target)
        with tempfile.TemporaryDirectory() as tmp:
            ContinuousEngineeringCompiler(seed=3).run_cycles(
                ["teleportation to Mars via a portal"], root=tmp, cycles=2, seed=3, now=FIXED_NOW
            )
        self.assertEqual(before, sha256_file(target))


if __name__ == "__main__":
    unittest.main()
