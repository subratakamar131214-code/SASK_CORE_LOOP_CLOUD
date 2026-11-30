"""Quality-diversity stepping-stone archive: insertion, novelty, mating, reload."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sask_v2.qd_archive import (
    DEFAULT_RELATIVE_PATH,
    SteppingStoneArchive,
    niche_key,
    normalize_descriptors,
)


def niche(depth: int, paradigm: str, tools, compute: str = "balanced") -> dict:
    return {
        "abstraction_depth": depth,
        "paradigm": paradigm,
        "tool_pattern": list(tools),
        "compute_profile": compute,
    }


class DescriptorTest(unittest.TestCase):
    def test_normalize_is_deterministic_and_slugged(self):
        left = normalize_descriptors(
            {"abstraction_depth": "3", "paradigm": "Graph Flow", "tool_pattern": ["Egraph", "egraph"]}
        )
        right = normalize_descriptors(
            {"abstraction_depth": 3, "paradigm": "graph-flow", "tool_pattern": ["egraph"]}
        )
        self.assertEqual(left, right)
        self.assertEqual(niche_key(left), niche_key(right))
        self.assertEqual(left["tool_pattern"], ["egraph"])


class InsertionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.archive = SteppingStoneArchive(root=self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_default_path_is_archive_dir(self):
        self.assertEqual(
            self.archive.path, (self.root / DEFAULT_RELATIVE_PATH).resolve()
        )

    def test_insert_persists_and_reloads(self):
        result = self.archive.insert("variant-a", 0.4, niche(2, "symbolic", ["prover"]), ["m1"])
        self.assertEqual(result["status"], "inserted")
        self.assertTrue(self.archive.path.is_file())
        reloaded = SteppingStoneArchive(root=self.root)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded.best()["score"], 0.4)

    def test_lower_score_novel_mechanism_is_retained(self):
        self.archive.insert("high", 0.8, niche(2, "symbolic", ["prover"]), ["alpha"])
        kept = self.archive.insert(
            "low-novel", 0.3, niche(2, "symbolic", ["prover"]), ["beta"]
        )
        self.assertEqual(kept["status"], "inserted")
        self.assertEqual(len(self.archive), 2)

    def test_dominated_variant_is_rejected(self):
        self.archive.insert("high", 0.8, niche(2, "symbolic", ["prover"]), ["alpha"])
        rejected = self.archive.insert(
            "worse", 0.2, niche(2, "symbolic", ["prover"]), ["alpha"]
        )
        self.assertEqual(rejected["status"], "dominated")
        self.assertEqual(len(self.archive), 1)

    def test_duplicate_source_niche_mechanisms_is_idempotent(self):
        payload = ("same", 0.5, niche(1, "hybrid", ["egraph"]), ["alpha"])
        self.archive.insert(*payload)
        again = self.archive.insert(*payload)
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual(len(self.archive), 1)

    def test_per_niche_cap_evicts_lowest(self):
        archive = SteppingStoneArchive(root=self.root, per_niche=2)
        archive.insert("one", 0.9, niche(1, "hybrid", ["a"]), ["m1"])
        archive.insert("two", 0.7, niche(1, "hybrid", ["a"]), ["m2"])
        third = archive.insert("three", 0.5, niche(1, "hybrid", ["a"]), ["m3"])
        self.assertEqual(third["status"], "inserted_evicted")
        self.assertEqual(len(archive.niche_map()[niche_key(niche(1, "hybrid", ["a"]))]), 2)
        self.assertEqual(len(archive), 2)

    def test_global_cap_is_enforced(self):
        archive = SteppingStoneArchive(root=self.root, max_entries=8)
        for index in range(12):
            archive.insert(
                f"v{index}",
                0.1 + index / 20.0,
                niche(index, f"p{index}", [f"t{index}"]),
                [f"m{index}"],
            )
        self.assertLessEqual(len(archive), 8)

    def test_corrupt_file_recovers_empty(self):
        path = self.root / DEFAULT_RELATIVE_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        archive = SteppingStoneArchive(root=self.root)
        self.assertEqual(len(archive), 0)
        archive.insert("fresh", 0.5, niche(1, "symbolic", ["prover"]), ["m"])
        self.assertEqual(len(SteppingStoneArchive(root=self.root)), 1)

    def test_saved_document_is_sorted_json(self):
        self.archive.insert("a", 0.5, niche(1, "symbolic", ["prover"]), ["m"])
        document = json.loads(self.archive.path.read_text(encoding="utf-8"))
        self.assertEqual(document["schema"], 1)
        self.assertIsInstance(document["variants"], list)


class PollinationTest(unittest.TestCase):
    def test_cross_pollination_prefers_distant_niche(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = SteppingStoneArchive(root=Path(raw))
            archive.insert(
                "symbolic", 0.9, niche(1, "symbolic", ["prover"], "lean"), ["constraint"]
            )
            archive.insert(
                "graph", 0.6, niche(5, "graph", ["egraph"], "heavy"), ["flow"]
            )
            proposals = archive.cross_pollinate(limit=2)
            self.assertEqual(len(proposals), 1)
            proposal = proposals[0]
            self.assertEqual(proposal["strategy"], "cross_pollination")
            self.assertEqual(len(proposal["parents"]), 2)
            self.assertGreater(proposal["distance"], 0.0)
            self.assertIn("constraint", proposal["mechanisms"])
            self.assertIn("flow", proposal["mechanisms"])

    def test_cross_pollination_needs_two_entries(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = SteppingStoneArchive(root=Path(raw))
            archive.insert("only", 0.5, niche(1, "symbolic", ["prover"]), ["m"])
            self.assertEqual(archive.cross_pollinate(limit=2), [])

    def test_cross_pollination_limit_zero(self):
        with tempfile.TemporaryDirectory() as raw:
            archive = SteppingStoneArchive(root=Path(raw))
            archive.insert("a", 0.5, niche(1, "symbolic", ["a"]), ["m1"])
            archive.insert("b", 0.5, niche(2, "graph", ["b"]), ["m2"])
            self.assertEqual(archive.cross_pollinate(limit=0), [])


class SafetyTest(unittest.TestCase):
    def test_archive_path_in_quarantine_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            with self.assertRaises(ValueError):
                SteppingStoneArchive(
                    root=root, path=root / "ip_quarantine" / "stepping_stones.json"
                )

    def test_archive_path_inside_state_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            with self.assertRaises(ValueError):
                SteppingStoneArchive(
                    root=root, path=root / "sask_v2" / "state" / "archive.json"
                )


if __name__ == "__main__":
    unittest.main()
