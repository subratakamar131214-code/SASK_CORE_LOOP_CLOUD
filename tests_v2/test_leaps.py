"""Physical-boundary / rubric-redefinition escalation gate and dossier packaging."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from sask_v2 import leaps


PHYSICAL_TEXT = (
    "The hypothesis predicts that a hardware apparatus with a calibrated sensor "
    "will show a measurable physical effect in the wet-lab."
)
RUBRIC_TEXT = (
    "The leap requires redefining the evaluation criterion and grading rubric "
    "for the locked benchmark definition."
)


def package(root: Path, kind: str = "physical", confidence: float = 0.9, now=None):
    return leaps.package_dossier(
        root=root,
        statement=PHYSICAL_TEXT if kind == "physical" else RUBRIC_TEXT,
        expected_mechanism="A measurable mechanism drives the predicted response.",
        derivation="A formal derivation and sandbox simulation predict the response.",
        falsification_criteria="Absence of the effect at the stated power falsifies it.",
        protocol=leaps.render_protocol(PHYSICAL_TEXT, kind),
        kind=kind,
        confidence=confidence,
        now=now,
    )


class DetectTest(unittest.TestCase):
    def test_physical_trigger(self):
        decision = leaps.detect(PHYSICAL_TEXT, 0.9)
        self.assertTrue(decision.triggered)
        self.assertEqual(decision.kind, "physical")
        self.assertIn("hardware", decision.matched_terms)

    def test_rubric_trigger_by_terms(self):
        decision = leaps.detect(RUBRIC_TEXT, 0.9)
        self.assertTrue(decision.triggered)
        self.assertEqual(decision.kind, "rubric_redefinition")

    def test_rubric_flag_forces_trigger(self):
        decision = leaps.detect("An ordinary software optimisation.", 0.95, rubric_redefinition=True)
        self.assertTrue(decision.triggered)
        self.assertEqual(decision.kind, "rubric_redefinition")

    def test_below_threshold_does_not_trigger(self):
        decision = leaps.detect(PHYSICAL_TEXT, 0.2)
        self.assertFalse(decision.triggered)
        self.assertEqual(decision.reason, "below_confidence_threshold")

    def test_no_match_does_not_trigger(self):
        decision = leaps.detect("A pure software refactor of the loop.", 0.95)
        self.assertFalse(decision.triggered)
        self.assertEqual(decision.reason, "no_boundary_match")

    def test_threshold_is_configurable(self):
        decision = leaps.detect(PHYSICAL_TEXT, 0.5, threshold=0.4)
        self.assertTrue(decision.triggered)


class ProtocolTest(unittest.TestCase):
    def test_physical_protocol_has_executable_steps(self):
        text = leaps.render_protocol(PHYSICAL_TEXT, "physical")
        self.assertIn("apparatus", text)
        self.assertIn("falsified", text.lower())

    def test_rubric_protocol_asks_for_blind_review(self):
        text = leaps.render_protocol(RUBRIC_TEXT, "rubric_redefinition")
        self.assertIn("review", text.lower())


class PackagingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_physical_dossier_layout(self):
        moment = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        result = package(self.root, "physical", 0.91, now=moment)
        self.assertEqual(result["status"], "packaged")
        self.assertTrue(result["path"].startswith("ip_quarantine/pending_leaps/"))
        self.assertTrue(result["folder"].startswith("20260102T030405Z_"))
        folder = self.root / "ip_quarantine" / "pending_leaps" / result["folder"]
        for name in (
            "hypothesis.md",
            "derivation.md",
            "falsification.md",
            "protocol.md",
            "alert.json",
            "a2ui.jsonl",
        ):
            self.assertTrue((folder / name).is_file(), name)
        alert = json.loads((folder / "alert.json").read_text(encoding="utf-8"))
        self.assertEqual(alert["record_type"], "sask_pending_leap")
        self.assertEqual(alert["kind"], "physical")
        self.assertEqual(alert["artifact_sha256"], result["sha256"])
        self.assertEqual(alert["review_action"], "sask.human_protocol_review")
        self.assertEqual(alert["status"], "pending")

    def test_a2ui_messages_are_emitted(self):
        result = package(self.root, "physical")
        self.assertGreater(result["a2ui_count"], 0)
        folder = self.root / "ip_quarantine" / "pending_leaps" / result["folder"]
        lines = [
            json.loads(line)
            for line in (folder / "a2ui.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        self.assertEqual(len(lines), result["a2ui_count"])
        joined = json.dumps(lines)
        self.assertIn("sask.human_review", joined)

    def test_rubric_dossier_is_packaged(self):
        result = package(self.root, "rubric_redefinition", 0.8)
        self.assertEqual(result["status"], "packaged")
        folder = self.root / "ip_quarantine" / "pending_leaps" / result["folder"]
        hypothesis = (folder / "hypothesis.md").read_text(encoding="utf-8")
        self.assertIn("rubric", hypothesis.lower())

    def test_duplicate_dossier_is_not_rewritten(self):
        first = package(self.root, "physical")
        second = package(self.root, "physical")
        self.assertEqual(second["status"], "duplicate")
        self.assertEqual(second["folder"], first["folder"])
        base = self.root / "ip_quarantine" / "pending_leaps"
        self.assertEqual(len([p for p in base.iterdir() if p.is_dir()]), 1)

    def test_unsupported_kind_rejected(self):
        with self.assertRaises(ValueError):
            package(self.root, "software")

    def test_short_fields_rejected(self):
        with self.assertRaises(ValueError):
            leaps.package_dossier(
                root=self.root,
                statement="too short",
                expected_mechanism="too short",
                derivation="too short",
                falsification_criteria="too short",
                protocol="too short",
                kind="physical",
                confidence=0.9,
            )


if __name__ == "__main__":
    unittest.main()
