"""Meta-strategy layer: plateau detection, proposals, and the immutability guard."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from sask_v2 import meta_strategy
from sask_v2.meta_strategy import (
    MetaStrategyProposal,
    MutationImmutableError,
    PlateauDetector,
    SelfModificationPipeline,
    assert_mutation_allowed,
    propose,
    validate_proposal,
)


class PlateauTest(unittest.TestCase):
    def test_flat_scores_trip_plateau_after_window(self):
        detector = PlateauDetector(window=3, min_improvement=0.01)
        detector.record(0.4)  # establishes the incumbent best
        states = [detector.record(0.4) for _ in range(3)]
        self.assertFalse(states[0]["plateau"])
        self.assertFalse(states[1]["plateau"])
        self.assertTrue(states[2]["plateau"])
        self.assertEqual(detector.recommendation()["mode"], "explore")
        self.assertEqual(detector.recommendation()["structural_rewrite_share"], 0.8)

    def test_improvement_resets_flat_counter(self):
        detector = PlateauDetector(window=2, min_improvement=0.01)
        detector.record(0.2)
        detector.record(0.2)
        detector.record(0.2)
        self.assertTrue(detector.state()["plateau"])
        detector.record(0.5)
        self.assertFalse(detector.state()["plateau"])
        self.assertEqual(detector.state()["flat_cycles"], 0)

    def test_recommendation_lists_representation_shifts_when_exploring(self):
        detector = PlateauDetector(window=1, min_improvement=0.01)
        detector.record(0.1)
        detector.record(0.1)
        recommendation = detector.recommendation()
        self.assertTrue(recommendation["plateau"])
        self.assertIn("symbolic_constraints", recommendation["representation_shifts"])
        self.assertGreater(len(recommendation["representation_shifts"]), 1)

    def test_exploit_recommendation_when_improving(self):
        detector = PlateauDetector(window=3)
        detector.record(0.1)
        recommendation = detector.recommendation()
        self.assertEqual(recommendation["mode"], "exploit")
        self.assertEqual(recommendation["local_tweak_share"], 0.8)


class ProposalTest(unittest.TestCase):
    def test_proposal_is_falsifiable_and_deterministic(self):
        state = {"plateau": True, "flat_cycles": 4, "best": 0.5}
        first = propose(state, seed=7, cycle=2, best_score=0.5)
        second = propose(state, seed=7, cycle=2, best_score=0.5)
        self.assertIsInstance(first, MetaStrategyProposal)
        left = first.to_dict()
        right = second.to_dict()
        left.pop("created_at")
        right.pop("created_at")
        self.assertEqual(left, right)
        ok, reason = validate_proposal(first)
        self.assertTrue(ok, reason)
        payload = first.to_dict()
        for field in ("hypothesis", "expected_mechanism", "falsification_test"):
            self.assertGreaterEqual(len(payload[field]), 20)
        self.assertIn(payload["target"], meta_strategy.META_TARGETS)
        self.assertIn(
            payload["representation_shift"],
            [item["id"] for item in meta_strategy.REPRESENTATION_SHIFTS],
        )

    def test_validate_rejects_short_fields(self):
        ok, reason = validate_proposal(
            {"hypothesis": "x", "expected_mechanism": "y", "falsification_test": "z"}
        )
        self.assertFalse(ok)
        self.assertIn("too short", reason)


class GuardTest(unittest.TestCase):
    SEALED = (
        "verify.py",
        "verify_integrity.json",
        "verify_golden_suite.json",
        "verify_holdout_suite.json",
        "cycle_telemetry.py",
        "scale_orchestrator.py",
        "novelty_vault.py",
        "sask_v2/boundary.py",
        "sask_v2/supervisor.py",
        "sask_v2/kernel_manifest.json",
        ".sask_ego_ratchet.json",
    )

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_every_sealed_file_is_rejected(self):
        for name in self.SEALED:
            with self.subTest(name=name):
                with self.assertRaises(MutationImmutableError):
                    assert_mutation_allowed([Path(name)], root=self.root)

    def test_quarantine_paths_are_rejected(self):
        for name in ("ip_quarantine/pending_leaps/x/hypothesis.md", "artifacts/private_candidates/x.py"):
            with self.subTest(name=name):
                with self.assertRaises(MutationImmutableError):
                    assert_mutation_allowed([Path(name)], root=self.root)

    def test_mutable_targets_are_allowed(self):
        for name in ("mutate.py", "telos_v2.py", "core.py", "sask_v2/ring/new.py"):
            with self.subTest(name=name):
                assert_mutation_allowed([Path(name)], root=self.root)

    def test_diff_header_touching_sealed_file_is_rejected(self):
        with self.assertRaises(MutationImmutableError):
            assert_mutation_allowed(
                [], root=self.root, diff_text="+++ b/verify.py\n--- a/verify.py\n"
            )

    def test_ast_write_literal_to_sealed_file_is_rejected(self):
        source = 'open("verify.py", "w", encoding="utf-8").write("x")\n'
        with self.assertRaises(MutationImmutableError):
            assert_mutation_allowed([], root=self.root, source_text=source)

    def test_path_write_method_to_sealed_file_is_rejected(self):
        source = (
            "from pathlib import Path\n"
            'Path("cycle_telemetry.py").write_text("x", encoding="utf-8")\n'
        )
        with self.assertRaises(MutationImmutableError):
            assert_mutation_allowed([], root=self.root, source_text=source)

    def test_read_only_open_of_sealed_file_is_allowed(self):
        source = 'data = open("verify.py", "r", encoding="utf-8").read()\n'
        assert_mutation_allowed([], root=self.root, source_text=source)

    def test_benign_write_is_allowed(self):
        source = 'from pathlib import Path\nPath("notes.txt").write_text("x")\n'
        assert_mutation_allowed([], root=self.root, source_text=source)


BASELINE = "def solve(x):\n    return x\n"
CANDIDATE = "def solve(x):\n    return x + 1\n"
CASES = [{"args": [1], "expect": 2}, {"args": [4], "expect": 5, "invariant": True}]


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.target = self.root / "telos_v2.py"
        self.target.write_text(BASELINE, encoding="utf-8")
        self.proposal = propose(
            {"plateau": True, "flat_cycles": 3, "best": 0.1}, seed=1, cycle=1
        ).to_dict()

    def tearDown(self):
        self._tmp.cleanup()

    def test_promote_then_commit_writes_candidate(self):
        pipeline = SelfModificationPipeline(root=self.root)
        staged = pipeline.stage(
            self.proposal, self.target, CANDIDATE, CASES, baseline_source=BASELINE
        )
        self.assertEqual(staged["status"], "staged")
        self.assertEqual(staged["decision"]["action"], "promote")
        committed = pipeline.commit()
        self.assertEqual(committed["status"], "committed")
        self.assertEqual(self.target.read_text(encoding="utf-8"), CANDIDATE)

    def test_regression_stages_but_refuses_commit(self):
        bad = "def solve(x):\n    return x - 1\n"
        pipeline = SelfModificationPipeline(root=self.root)
        staged = pipeline.stage(
            self.proposal, self.target, bad, CASES, baseline_source=BASELINE
        )
        self.assertEqual(staged["status"], "staged")
        decision = staged["decision"]
        self.assertEqual(decision["action"], "rollback")
        refused = pipeline.commit()
        self.assertEqual(refused["status"], "refused")
        self.assertEqual(self.target.read_text(encoding="utf-8"), BASELINE)

    def test_commit_conflict_when_target_changes_after_staging(self):
        pipeline = SelfModificationPipeline(root=self.root)
        pipeline.stage(
            self.proposal, self.target, CANDIDATE, CASES, baseline_source=BASELINE
        )
        self.target.write_text("def solve(x):\n    return x * 2\n", encoding="utf-8")
        result = pipeline.commit()
        self.assertEqual(result["status"], "conflict")

    def test_sealed_target_is_rejected_before_any_write(self):
        sealed = self.root / "verify.py"
        pipeline = SelfModificationPipeline(root=self.root)
        with self.assertRaises(MutationImmutableError):
            pipeline.stage(
                self.proposal, sealed, CANDIDATE, CASES, baseline_source=BASELINE
            )
        self.assertFalse(sealed.exists())

    def test_invalid_proposal_is_rejected(self):
        pipeline = SelfModificationPipeline(root=self.root)
        result = pipeline.stage(
            {"hypothesis": "x"},
            self.target,
            CANDIDATE,
            CASES,
            baseline_source=BASELINE,
        )
        self.assertEqual(result["status"], "rejected")

    def test_syntax_error_candidate_is_rejected(self):
        pipeline = SelfModificationPipeline(root=self.root)
        result = pipeline.stage(
            self.proposal,
            self.target,
            "def solve(:\n",
            CASES,
            baseline_source=BASELINE,
        )
        self.assertEqual(result["status"], "rejected")
        self.assertIn("syntax", result["reason"])


if __name__ == "__main__":
    unittest.main()
