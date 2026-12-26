"""Tests for the four-stage build protocol (toy, skeleton, friction, ship)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import build_protocol as bp
from engines.synthesis.artifact_evolver import ArtifactEvolver


def _write_telemetry(root: Path, records) -> Path:
    path = root / "cycle_telemetry.jsonl"
    with path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")
    return path


class ImpossibleToyTest(unittest.TestCase):
    def test_toy_source_is_minimal_and_self_contained(self) -> None:
        for kind in ("calculator", "verifier", "script", "custom_artifact"):
            source = bp.minimal_toy_source(kind, {"expression": "x + 1"})
            self.assertLessEqual(bp.toy_line_count(source), bp.MINIMAL_TOY_MAX_LINES)
        self.assertIn("def compute", bp.minimal_toy_source("calculator", {"expression": "x * y"}))
        self.assertIn("def verify", bp.minimal_toy_source("verifier", {"expression": "x >= 0"}))

    def test_toy_clears_verify_py_for_supported_kinds(self) -> None:
        for kind in ("calculator", "verifier", "script"):
            verdict = bp.prove_toy_for_spec(kind, {"expression": "x + 1"})
            self.assertTrue(verdict["ok"], verdict)
            self.assertEqual(verdict["stage"], "impossible_toy")
            self.assertLessEqual(verdict["line_count"], bp.MINIMAL_TOY_MAX_LINES)

    def test_missing_or_oversized_toy_fails(self) -> None:
        empty = bp.prove_toy("")
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["reason"], "toy_source_missing")
        oversized = "x = 1\n" * (bp.MINIMAL_TOY_MAX_LINES + 5)
        too_large = bp.prove_toy(oversized)
        self.assertFalse(too_large["ok"])
        self.assertEqual(too_large["reason"], "toy_too_large")

    def test_failing_toy_is_rejected(self) -> None:
        source = "def compute(x=1):\n    raise RuntimeError('boom')\n"
        verdict = bp.prove_toy(source, entrypoint="compute", cases=[[]])
        self.assertFalse(verdict["ok"])
        self.assertEqual(verdict["status"], "fail")


class UglySkeletonTest(unittest.TestCase):
    def test_skeleton_passes_when_pipeline_files_exist(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "engineer.py").write_text("x = 1\n", encoding="utf-8")
            (root / "verify.py").write_text("y = 1\n", encoding="utf-8")
            (root / "state").mkdir()
            (root / "state" / "relay_state.json").write_text(
                json.dumps({"active_runner": "github_actions"}), encoding="utf-8"
            )
            result = bp.skeleton_check(root)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["active_runner"], "github_actions")

    def test_skeleton_fails_without_relay_state(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "engineer.py").write_text("x = 1\n", encoding="utf-8")
            (root / "verify.py").write_text("y = 1\n", encoding="utf-8")
            result = bp.skeleton_check(root)
            self.assertFalse(result["ok"])
            self.assertIn("missing:state/relay_state.json", result["problems"])

    def test_repo_skeleton_is_valid(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        result = bp.skeleton_check(repo_root)
        self.assertTrue(result["ok"], result)


class FollowTheFrictionTest(unittest.TestCase):
    def test_collect_friction_reads_real_telemetry_signals(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            path = _write_telemetry(
                root,
                [
                    {"record_type": "engineer_cycle", "ts": "t1", "metrics": {"engineer_attempted": 3, "engineer_succeeded": 1}, "wall_hit_reasons": ["verify timeout"]},
                    {"record_type": "relay_event", "ts": "t2", "status": "fail", "reason": "409 machine_cooldown"},
                    {"record_type": "relay_event", "ts": "t2", "status": "fail", "reason": "409 machine_cooldown"},
                    {"record_type": "relay_event", "ts": "t3", "status": "fail", "reason": "rate limit 429"},
                    {"record_type": "engineer_cycle", "ts": "t4", "metrics": {"engineer_attempted": 2, "engineer_succeeded": 2}},
                ],
            )
            signals = bp.collect_friction(path, limit=10)
            kinds = {item["kind"] for item in signals}
            self.assertIn("timeout", kinds)
            self.assertIn("cooldown", kinds)
            self.assertIn("rate_limit", kinds)
            cooldown = [item for item in signals if item["kind"] == "cooldown"][0]
            self.assertEqual(cooldown["count"], 2)

    def test_no_telemetry_means_no_friction(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            self.assertEqual(bp.collect_friction(root / "missing.jsonl"), [])
            clean = _write_telemetry(
                root,
                [{"record_type": "engineer_cycle", "metrics": {"engineer_attempted": 1, "engineer_succeeded": 1}}],
            )
            self.assertEqual(bp.collect_friction(clean), [])

    def test_evolver_skips_speculative_work_without_friction(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            evolver = ArtifactEvolver(repo_root=root)
            outcome = evolver.evolve_from_friction()
            self.assertEqual(outcome["status"], "skipped_no_friction")
            self.assertEqual(outcome["action"], "skipped")
            self.assertEqual(outcome["targets"], [])

    def test_evolver_evolves_from_logged_friction(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _write_telemetry(
                root,
                [{"record_type": "relay_event", "ts": "t1", "status": "fail", "reason": "verify timeout"}],
            )
            evolver = ArtifactEvolver(repo_root=root)
            outcome = evolver.evolve_from_friction(seed=1)
            self.assertEqual(outcome["action"], "evolved_from_friction")
            self.assertTrue(outcome["ok"], outcome)
            self.assertIsNotNone(outcome["artifact_id"])
            self.assertTrue(outcome["targets"][0]["toy_ok"])
            events = [
                json.loads(line)
                for line in (root / "cycle_telemetry.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(
                any(e.get("record_type") == "artifact_synthesis" and e.get("action") in ("created", "updated_in_place") for e in events)
            )


class ShipUnreadyTest(unittest.TestCase):
    def test_passing_minimal_iteration_is_ready(self) -> None:
        gate = bp.ship_gate(toy_attempted=1, toy_passed=1, toy_failed=0, skeleton_ok=True)
        self.assertTrue(gate["ready"])
        self.assertTrue(gate["minimal_passing_iteration"])

    def test_failed_toy_is_not_ready(self) -> None:
        gate = bp.ship_gate(toy_attempted=1, toy_passed=0, toy_failed=1, skeleton_ok=True)
        self.assertFalse(gate["ready"])
        self.assertIn("toy_verification_failed", gate["reasons"])


class EngineerWiringTest(unittest.TestCase):
    def test_engineer_toy_gate_blocks_full_synthesis(self) -> None:
        from engineer import EngineeringEngine

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            _write_telemetry(
                root,
                [{"record_type": "relay_event", "ts": "t1", "status": "fail", "reason": "verify timeout"}],
            )
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            calls = []

            class DummyEvolver:
                def evolve(self, **kwargs):
                    calls.append(kwargs)
                    return {"ok": True, "artifact_id": "a1", "version": 1}

            engine.artifact_evolver = DummyEvolver()
            engine._prove_minimal_toy = lambda kind, spec: {"ok": False, "reason": "toy_verification_failed"}
            blocked = engine.synthesize_artifact(kind="calculator", spec={"expression": "x"})
            self.assertEqual(blocked["status"], "toy_failed")
            self.assertEqual(calls, [])

            engine._prove_minimal_toy = lambda kind, spec: {"ok": True, "line_count": 12}
            passed = engine.synthesize_artifact(kind="calculator", spec={"expression": "x"})
            self.assertTrue(passed["ok"])
            self.assertEqual(len(calls), 1)

    def test_engineer_blocks_speculation_without_friction(self) -> None:
        from engineer import EngineeringEngine

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            engine = EngineeringEngine(repo_root=root, dry_run=True, telemetry=False)
            outcome = engine.synthesize_artifact(kind="calculator", spec={"expression": "x"})
            self.assertEqual(outcome["status"], "blocked_no_friction")
            self.assertEqual(outcome["stage"], "follow_the_friction")


if __name__ == "__main__":
    unittest.main()
