"""Tests for the unified solver registry metadata and adapter gating."""

from __future__ import annotations

import os
import unittest
from unittest import mock

import solver_registry


class TestSolverRegistry(unittest.TestCase):
    def setUp(self) -> None:
        solver_registry.clear_custom_backends()

    def tearDown(self) -> None:
        solver_registry.clear_custom_backends()

    def test_every_backend_declares_required_metadata(self) -> None:
        snap = solver_registry.snapshot()
        self.assertTrue(snap["metadata_valid"], snap["metadata_problems"])
        self.assertEqual(snap["outcomes"], list(solver_registry.OUTCOMES))
        for entry in snap["backends"]:
            for key in solver_registry.REQUIRED_METADATA:
                self.assertIn(key, entry, f"{entry.get('name')} missing {key}")
                self.assertTrue(entry[key], f"{entry.get('name')} empty {key}")
            self.assertIn(entry["maturity_tier"], solver_registry.MATURITY_TIERS)
            self.assertTrue(set(entry["outcome"]).issubset(set(solver_registry.OUTCOMES)))

    def test_outcome_from_status_vocabulary(self) -> None:
        self.assertEqual(solver_registry.outcome_from_status("proved"), "proved")
        self.assertEqual(
            solver_registry.outcome_from_status("falsified"),
            "disproved_with_counterexample",
        )
        self.assertEqual(solver_registry.outcome_from_status("timeout"), "timeout")
        self.assertEqual(solver_registry.outcome_from_status("weird"), "unknown_undecidable")
        self.assertEqual(solver_registry.outcome_from_status("skipped"), "out_of_fragment")

    def test_optional_flags_default_off(self) -> None:
        env = {
            "ENABLE_RUST_BACKEND": "0",
            "ENABLE_RATTLE_ADAPTER": "0",
            "ENABLE_BLOOD_EXPERIMENTAL": "0",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            for name in ("rust_backend", "rattle_adapter", "blood_experimental"):
                entry = solver_registry.get_backend(name)
                self.assertIsNotNone(entry)
                self.assertEqual(entry["flag_value"], "0")
                self.assertFalse(entry["available"])
                self.assertFalse(entry["auto_install"])

    def test_rust_is_stable_and_gate_eligible_when_enabled(self) -> None:
        with mock.patch.dict(os.environ, {"ENABLE_RUST_BACKEND": "1"}, clear=False):
            with mock.patch("solver_registry._has_binary", return_value=True):
                entry = solver_registry.get_backend("rust_backend")
                self.assertTrue(entry["available"])
                self.assertEqual(entry["maturity_tier"], "stable")
                self.assertTrue(entry["gate_eligible"])
                self.assertTrue(solver_registry.is_promotable("rust_backend"))

    def test_rattle_is_research_only_and_never_promotable(self) -> None:
        with mock.patch.dict(os.environ, {"ENABLE_RATTLE_ADAPTER": "1"}, clear=False):
            with mock.patch("solver_registry._has_module", return_value=True):
                entry = solver_registry.get_backend("rattle_adapter")
                self.assertTrue(entry["available"])
                self.assertEqual(entry["maturity_tier"], "research_preview")
                self.assertFalse(entry["gate_eligible"])
                self.assertFalse(entry["release_gate"])
                self.assertFalse(entry["auto_install"])
                self.assertFalse(solver_registry.is_promotable("rattle_adapter"))
                self.assertIn("x86_64/Linux", " ".join(entry["domain_assumptions"]))

    def test_blood_is_quarantined_pre_alpha(self) -> None:
        with mock.patch.dict(os.environ, {"ENABLE_BLOOD_EXPERIMENTAL": "1"}, clear=False):
            with mock.patch("solver_registry._has_module", return_value=True):
                entry = solver_registry.get_backend("blood_experimental")
                self.assertTrue(entry["available"])
                self.assertEqual(entry["maturity_tier"], "experimental_pre_alpha")
                self.assertFalse(entry["gate_eligible"])
                self.assertFalse(entry["release_gate"])
                self.assertFalse(solver_registry.is_promotable("blood_experimental"))

    def test_custom_backend_registration_requires_metadata(self) -> None:
        ok, problems = solver_registry.register_custom_backend(
            {"name": "bad_custom", "domain": ["logic"]}
        )
        self.assertFalse(ok)
        self.assertIn("missing:variant", problems)

        complete = {
            "name": "good_custom",
            "domain": ["arithmetic"],
            "variant": ["linear_q"],
            "language_or_solver": "Python stdlib",
            "logic_system": "linear arithmetic over Q",
            "axioms": ["field_axioms_Q"],
            "domain_assumptions": ["exact rationals"],
            "trusted_base": "test custom module",
            "maturity_tier": "research_preview",
            "outcome": ["proved", "unknown_undecidable"],
        }
        ok, problems = solver_registry.register_custom_backend(complete)
        self.assertTrue(ok, problems)
        self.assertEqual(solver_registry.get_backend("good_custom")["name"], "good_custom")
        self.assertFalse(solver_registry.get_backend("good_custom")["release_gate"])


if __name__ == "__main__":
    unittest.main()
