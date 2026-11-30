"""End-to-end wiring: mutate facade, telos_v2 plateau/metadata, core hooks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core import AutomationKernel, CycleMetrics
from mutate import MetaStrategyEditor, SteppingStoneMutator
from sask_v2.meta_strategy import PlateauDetector, propose
from telos_v2 import EpistemicCuriosityEngine


BASELINE = "def solve(x):\n    return x\n"
CANDIDATE = "def solve(x):\n    return x + 1\n"
CASES = [
    {"args": [1], "expect": 2},
    {"args": [3], "expect": 4, "invariant": True},
]


class MutateFacadeTest(unittest.TestCase):
    def test_record_and_snapshot_round_trip(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            inserted = SteppingStoneMutator.record_variant(
                "variant",
                0.6,
                {"abstraction_depth": 2, "paradigm": "symbolic", "tool_pattern": ["prover"]},
                ["constraint"],
                root=root,
            )
            self.assertEqual(inserted["status"], "inserted")
            snapshot = SteppingStoneMutator.snapshot(root=root)
            self.assertEqual(snapshot["stats"]["entries"], 1)
            self.assertEqual(snapshot["best"]["score"], 0.6)

    def test_gate_and_record_promotes_improvement(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            result = SteppingStoneMutator.gate_and_record(
                CANDIDATE,
                BASELINE,
                CASES,
                descriptors={"abstraction_depth": 3, "paradigm": "graph", "tool_pattern": ["egraph"]},
                mechanisms=["mating"],
                root=root,
            )
            self.assertEqual(result["decision"]["action"], "promote")
            self.assertIsNotNone(result["archive"])
            self.assertEqual(SteppingStoneMutator.snapshot(root=root)["stats"]["entries"], 1)

    def test_gate_and_record_rolls_back_regression(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            result = SteppingStoneMutator.gate_and_record(
                "def solve(x):\n    return x\n",
                BASELINE,
                [{"args": [1], "expect": 2, "invariant": True}],
                descriptors={"abstraction_depth": 1, "paradigm": "empirical", "tool_pattern": []},
                root=root,
            )
            self.assertEqual(result["decision"]["action"], "rollback")
            self.assertIsNone(result["archive"])

    def test_meta_strategy_editor_commits_promoted_edit(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            target = root / "telos_v2.py"
            target.write_text(BASELINE, encoding="utf-8")
            proposal = propose(
                {"plateau": True, "flat_cycles": 3, "best": 0.1}, seed=2, cycle=2
            ).to_dict()
            outcome = MetaStrategyEditor.stage_and_commit(
                proposal,
                target,
                CANDIDATE,
                CASES,
                baseline_source=BASELINE,
                root=root,
            )
            self.assertEqual(outcome["stage"]["status"], "staged")
            self.assertEqual(outcome["commit"]["status"], "committed")
            self.assertEqual(target.read_text(encoding="utf-8"), CANDIDATE)


class TelosPlateauTest(unittest.TestCase):
    def test_plateau_recommendation_and_proposal(self):
        with tempfile.TemporaryDirectory() as raw:
            engine = EpistemicCuriosityEngine(
                state_path=Path(raw) / "curiosity.json",
                plateau_window=1,
                plateau_min_improvement=0.01,
            )
            engine.record_validation(0.3)
            state = engine.record_validation(0.3)
            self.assertTrue(state["plateau"])
            recommendation = engine.strategy_recommendation()
            self.assertEqual(recommendation["mode"], "explore")
            proposal = engine.propose_meta_strategy(cycle=3)
            self.assertIn("hypothesis", proposal)
            self.assertIn("falsification_test", proposal)
            self.assertIn(proposal["target"], ("mutation_selection", "abstraction", "goal_generation"))

    def test_hypothesis_metadata_carries_falsification(self):
        engine = EpistemicCuriosityEngine()
        hypotheses = engine.generate_hypotheses(count=1)
        self.assertTrue(hypotheses)
        metadata = hypotheses[0].to_dict()["metadata"]
        for field in ("hypothesis", "expected_mechanism", "falsification_test"):
            self.assertIn(field, metadata)
            self.assertGreaterEqual(len(metadata[field]), 20)


class CoreCeilingTest(unittest.TestCase):
    def _kernel(self, root: Path) -> AutomationKernel:
        return AutomationKernel(workspace_root=root, extensions_enabled=False)

    def _metrics(self, cycle: int) -> CycleMetrics:
        return CycleMetrics(
            cycle_index=cycle,
            started_at="2026-01-01T00:00:00Z",
            completed_at=f"2026-01-01T00:0{cycle}:00Z",
            duration_seconds=1.5,
            milestones_total=1,
            milestones_completed=1,
            milestones_failed=0,
            system_mastery=0.4,
            success=True,
            details={},
        )

    def test_archive_and_plateau_hooks(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            kernel = self._kernel(root)
            kernel._plateau_detector = PlateauDetector(window=1, min_improvement=0.01)
            details = {"extensions": {"curiosity": {"available": False}}, "curiosity": {"hypotheses": 2}}
            first = kernel._record_autonomy_ceiling(self._metrics(1), details)
            self.assertEqual(first["archive"]["status"], "inserted")
            self.assertTrue((root / "archive" / "stepping_stones.json").is_file())
            second = kernel._record_autonomy_ceiling(self._metrics(2), details)
            self.assertTrue(second["plateau"]["plateau"])
            self.assertIn("meta_strategy", second)
            self.assertEqual(second["search_allocation"]["mode"], "explore")
            self.assertIn("autonomy_ceiling", details)

    def test_pending_leap_is_packaged_under_quarantine(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            kernel = self._kernel(root)
            hypotheses = [
                {
                    "statement": "A hardware sensor apparatus will show a measurable effect.",
                    "score": 0.93,
                    "free_energy": 0.05,
                    "metadata": {
                        "hypothesis": "A hardware sensor apparatus will show a measurable physical effect in the lab.",
                        "expected_mechanism": "The physical coupling raises the measured response above noise.",
                        "falsification_test": "Reject if no effect appears at the stated statistical power.",
                    },
                }
            ]
            report = kernel._package_pending_leap(hypotheses)
            self.assertIsNotNone(report)
            self.assertEqual(report["status"], "packaged")
            self.assertEqual(report["kind"], "physical")
            dossier = root / report["path"]
            self.assertTrue(dossier.is_dir())
            self.assertTrue((dossier / "hypothesis.md").is_file())

    def test_low_confidence_hypothesis_is_not_packaged(self):
        with tempfile.TemporaryDirectory() as raw:
            kernel = self._kernel(Path(raw))
            hypotheses = [
                {
                    "statement": "A hardware sensor apparatus will show a measurable effect.",
                    "score": 0.1,
                    "metadata": {},
                }
            ]
            self.assertIsNone(kernel._package_pending_leap(hypotheses))


if __name__ == "__main__":
    unittest.main()
