"""Simulated World Architect: determinism, step control, snapshots, provenance."""

from __future__ import annotations

import math
import unittest

from sim_world import (
    FORMAL_MATH,
    REAL_PHYSICS,
    SIM_RULE,
    SimError,
    SimWorld,
    deterministic_probe,
)


def decay_world(seed: int = 0, initial: float = 1.0, decay: float = 0.2) -> SimWorld:
    world = SimWorld(seed=seed, name="decay")
    world.define_variable("signal", initial, kind="float")
    world.define_variable("energy", 1.0, kind="float")

    def decay_rule(state, context):
        cost = decay * abs(float(state["signal"])) * context.dt
        state["signal"] = max(0.0, float(state["signal"]) - cost)
        state["energy"] = max(0.0, float(state["energy"]) - cost)

    world.add_rule("decay", decay_rule, priority=10)
    return world


class DeterminismTest(unittest.TestCase):
    def test_same_seed_same_trajectory(self):
        first = decay_world(seed=11)
        first.run(6, 0.5)
        second = decay_world(seed=11)
        second.run(6, 0.5)
        self.assertEqual(first.trajectory_digest(), second.trajectory_digest())
        self.assertEqual(first.state_hash(), second.state_hash())

    def test_different_seed_differs_when_rng_used(self):
        def draw_world(seed):
            world = SimWorld(seed=seed)
            world.define_variable("x", 0.0, kind="float")
            world.add_rule("draw", lambda s, c: {"x": c.rng.random()})
            world.run(3)
            return world

        self.assertNotEqual(
            draw_world(1).trajectory_digest(),
            draw_world(2).trajectory_digest(),
        )


class StepControlTest(unittest.TestCase):
    def test_scalar_dt_accumulates_time(self):
        world = decay_world()
        records = world.run(4, 0.25)
        self.assertEqual(len(records), 4)
        self.assertAlmostEqual(world.inspect_state()["t"], 1.0, places=9)
        self.assertEqual(world.inspect_state()["step"], 4)

    def test_variable_dt_schedule(self):
        world = decay_world()
        world.run(3, dt=[0.1, 0.2, 0.5])
        self.assertAlmostEqual(world.inspect_state()["t"], 0.8, places=9)

    def test_pause_skips_and_resume_continues(self):
        world = decay_world()
        world.step(0.5)
        self.assertFalse(world.paused)
        world.pause()
        skipped = world.step(0.5)
        self.assertTrue(skipped["skipped"])
        self.assertTrue(skipped["paused"])
        self.assertEqual(world.inspect_state()["step"], 1)
        world.resume()
        world.step(0.5)
        self.assertEqual(world.inspect_state()["step"], 2)

    def test_invalid_dt_rejected(self):
        world = decay_world()
        for bad in (0, -1.0, float("inf"), True, "nope"):
            with self.assertRaises(SimError):
                world.step(bad)


class InspectionTest(unittest.TestCase):
    def test_full_state_inspection(self):
        world = decay_world()
        state = world.inspect_state()
        self.assertEqual(state["provenance"], SIM_RULE)
        self.assertEqual(state["mode"], "software_simulation")
        self.assertFalse(state["claims_physical_reality"])
        self.assertEqual(set(state["variable_values"]), {"signal", "energy"})
        self.assertEqual(set(state["variables"]), {"signal", "energy"})
        self.assertEqual(state["rules"][0]["provenance"], SIM_RULE)
        self.assertTrue(all(math.isfinite(v) for v in state["variable_values"].values()))

    def test_duplicate_rule_rejected(self):
        world = decay_world()
        with self.assertRaises(SimError):
            world.add_rule("decay", lambda s, c: None)


class SnapshotTest(unittest.TestCase):
    def test_restore_reproduces_future_including_rng(self):
        world = SimWorld(seed=7)
        world.define_variable("x", 0.0, kind="float")
        world.add_rule("draw", lambda s, c: {"x": c.rng.random()})
        world.run(2)
        snapshot_id = world.snapshot("checkpoint")
        self.assertIn(snapshot_id, world.list_snapshots())
        world.run(2)
        expected_last_two = world.trace(limit=2)
        world.restore(snapshot_id)
        self.assertEqual(world.inspect_state()["step"], 2)
        world.run(2)
        replayed_last_two = world.trace(limit=2)
        self.assertEqual(replayed_last_two, expected_last_two)

    def test_restore_unknown_snapshot_raises(self):
        world = decay_world()
        with self.assertRaises(SimError):
            world.restore("missing")

    def test_reset_returns_to_initial(self):
        world = decay_world()
        initial = world.state_values()
        world.run(3, 0.5)
        world.reset()
        self.assertEqual(world.state_values(), initial)
        self.assertEqual(world.inspect_state()["step"], 0)


class ProvenanceTest(unittest.TestCase):
    def test_variables_reject_non_sim_labels(self):
        world = SimWorld()
        for label in (REAL_PHYSICS, FORMAL_MATH):
            with self.assertRaises(SimError):
                world.define_variable("x", 1.0, provenance=label)

    def test_rules_reject_non_sim_labels(self):
        world = SimWorld()
        for label in (REAL_PHYSICS, FORMAL_MATH):
            with self.assertRaises(SimError):
                world.add_rule("r", lambda s, c: None, provenance=label)

    def test_assertions_reject_non_sim_labels(self):
        world = SimWorld()
        for label in (REAL_PHYSICS, FORMAL_MATH):
            with self.assertRaises(SimError):
                world.add_assertion("a", lambda s: True, provenance=label)

    def test_telemetry_never_claims_reality(self):
        world = decay_world()
        world.run(1)
        telemetry = world.get_telemetry()
        self.assertEqual(telemetry["provenance"], SIM_RULE)
        self.assertFalse(telemetry["claims_physical_reality"])


class FailureTest(unittest.TestCase):
    def test_rule_failure_is_atomic_and_rolls_back_rng(self):
        def build(with_boom: bool) -> SimWorld:
            world = SimWorld(seed=9)
            world.define_variable("x", 0.0, kind="float")

            def draw(state, context):
                state["x"] = context.rng.random()

            world.add_rule("draw", draw, priority=0)
            if with_boom:
                def boom(state, context):
                    context.rng.random()
                    raise RuntimeError("virtual failure")

                world.add_rule("boom", boom, priority=5)
            world.run(1)
            return world

        with_boom = build(True)
        without_boom = build(False)
        self.assertEqual(len(with_boom.failures()), 1)
        self.assertEqual(with_boom.failures()[0]["type"], "rule_error")
        # RNG consumed by the failing rule must be rolled back, so the later
        # draw rule yields the same value as when the rule never existed.
        self.assertAlmostEqual(
            with_boom.get_variable("x"),
            without_boom.get_variable("x"),
            places=12,
        )
        self.assertEqual(with_boom.last_step()["fired_rules"], ["draw"])

    def test_assertion_failure_is_recorded(self):
        world = SimWorld()
        world.define_variable("x", 0.0, kind="float")
        world.add_rule("grow", lambda s, c: {"x": float(s["x"]) + 1.0})
        world.add_assertion("bounded", lambda s: float(s["x"]) <= 0.5)
        record = world.step(1.0)
        self.assertEqual(record["failure_count"], 1)
        self.assertEqual(world.failures()[0]["type"], "assertion_failed")

    def test_failing_rule_is_deterministic_across_runs(self):
        def build() -> SimWorld:
            world = SimWorld(seed=4)
            world.define_variable("x", 0.0, kind="float")

            def boom(state, context):
                context.rng.random()
                raise RuntimeError("boom")

            world.add_rule("boom", boom, priority=5)
            world.add_rule("draw", lambda s, c: {"x": c.rng.random()}, priority=0)
            world.run(3)
            return world

        first, second = build(), build()
        self.assertEqual(first.trajectory_digest(), second.trajectory_digest())


class DeterministicProbeTest(unittest.TestCase):
    def test_probe_replays_exactly_without_reality_claim(self):
        probe = deterministic_probe(seed=3, steps=6, dt=0.5)
        self.assertTrue(probe["ok"])
        self.assertTrue(probe["deterministic"])
        self.assertEqual(probe["digest"], probe["replay_digest"])
        self.assertEqual(probe["provenance"], SIM_RULE)
        self.assertFalse(probe["claims_physical_reality"])
        self.assertEqual(probe["failures"], [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
