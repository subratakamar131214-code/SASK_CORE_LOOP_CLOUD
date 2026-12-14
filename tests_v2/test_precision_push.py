"""Tests for v2.0-autonomy boundary-push capabilities across SASK."""

from __future__ import annotations

import json
import time
from pathlib import Path

from crypto_audit.formal_verifier import (
    ControlledAxiomRegistry,
    prove_with_stepping_stones,
    tighten_bounds_z3,
)
from crypto_audit.kernel_bench import SpecialistSolverRegistry
from cycle_telemetry import record_precision_telemetry
from mutate import ConstraintGuidedMutator
from research_vaults import VaultRouter
from sask_v2.precision import (
    BoundsTracker,
    BranchAndBoundSolver,
    OODDetector,
    PrecisionTier,
    StateFusionEngine,
    UNKNOWN_VALUE,
    VerificationCoverage,
    run_with_degradation,
)
from scale_orchestrator import orchestrate_with_guardrails
from sim_world.architect import fuse_world_observations
from telos_v2 import deliberate_and_rank


def test_degradation_ladder_falls_back_cleanly():
    def peak():
        raise RuntimeError("solver limit")

    def sweet():
        return {"answer": 42}

    res = run_with_degradation(
        {
            PrecisionTier.ABSOLUTE_PEAK: peak,
            PrecisionTier.SWEET_SPOT: sweet,
            PrecisionTier.GOOD_ENOUGH: lambda: {"answer": 0},
        },
        validator=lambda v: isinstance(v, dict) and v.get("answer") == 42,
    )
    assert res.ok is True
    assert res.tier_used == PrecisionTier.SWEET_SPOT
    assert res.coverage == VerificationCoverage.BOUNDED
    assert res.degraded is True
    assert len(res.attempts) == 2


def test_branch_and_bound_prunes_and_tracks_bounds():
    solver = BranchAndBoundSolver(max_nodes=500, timeout_seconds=1.0, symmetry_breaking=True)
    # 3 variables in {1, 2, 3} with sum >= 5
    domains = [[1, 2, 3], [1, 2, 3], [1, 2, 3]]
    res = solver.solve(
        domains,
        cost_fn=lambda a: float(sum(a)),
        lower_bound_fn=lambda p, n: float(sum(p) + (n - len(p)) * 1),
        constraint_fn=lambda p: len(p) < 3 or sum(p) >= 5,
    )
    assert res.solved is True
    assert res.best_cost == 5.0
    assert res.bounds.coverage == VerificationCoverage.EXACT_VERIFIED
    assert res.bounds.optimality_gap == 0.0
    assert res.pruned_symmetry > 0 or res.pruned_constraint > 0


def test_state_fusion_staleness_causal_and_conflicts():
    engine = StateFusionEngine(default_ttl_seconds=10.0)
    t0 = 1000.0
    ok, _ = engine.ingest("temp", 21.5, source="sensor_a", observed_at_epoch=t0, confidence=0.7, causal_seq=2)
    assert ok is True
    # Out-of-order delayed causal update is rejected
    ok_late, reason = engine.ingest("temp", 19.0, source="sensor_b", observed_at_epoch=t0, causal_seq=1)
    assert ok_late is False
    assert reason == "out_of_order_causal_seq"

    # Fresh resolution succeeds
    fresh = engine.resolve("temp", now_epoch=t0 + 2.0)
    assert fresh["known"] is True
    assert fresh["value"] == 21.5

    # Stale resolution returns explicit UNKNOWN
    stale = engine.resolve("temp", now_epoch=t0 + 50.0)
    assert stale["known"] is False
    assert stale["stale"] is True
    assert stale["value"] == UNKNOWN_VALUE


def test_ood_detector_flags_outliers_and_disagreement():
    det = OODDetector(z_threshold=2.5, disagreement_threshold=0.2)
    det.observe_baseline([1.0, 1.1, 0.9, 1.0, 1.05, 0.95])
    assert det.check_scalar(1.02)["ood"] is False
    assert det.check_scalar(10.0)["ood"] is True
    assert det.check_heuristic_disagreement([0.8, 0.85])["disagreement"] is False
    assert det.check_heuristic_disagreement([0.2, 0.9])["disagreement"] is True


def test_stepping_stone_lemmas_and_controlled_axioms():
    proof = prove_with_stepping_stones(
        [
            {"name": "base_nonneg", "check": lambda _: True},
            {"name": "monotone_step", "depends_on": ["base_nonneg"], "check": lambda p: "base_nonneg" in p},
        ],
        goal_name="bounded_induction",
    )
    assert proof["ok"] is True
    assert proof["coverage"] == "exact_verified"

    tight = tighten_bounds_z3(0.0, 10.0, lambda x: x >= 3.0, steps=20)
    assert tight["best_feasible"] is not None
    assert abs(tight["best_feasible"] - 3.0) < 1e-3

    reg = ControlledAxiomRegistry()
    good = reg.register("nonneg_energy", "energy >= 0", consistency_check=lambda _: True)
    bad_unsafe = reg.register("bad_exec", "eval('1+1')")
    bad_guard = reg.register("bad_guard", "bypass", safety_tags=("weaken_immutability",))
    assert good["accepted"] is True
    assert bad_unsafe["accepted"] is False
    assert bad_guard["accepted"] is False


def test_specialist_solver_portfolio_and_promotion_gates():
    portfolio = SpecialistSolverRegistry()
    # Unverified candidate must not be promoted
    rej = portfolio.register_candidate(
        "broken_peak",
        tier="absolute_peak",
        capabilities=("factor",),
        solver_fn=lambda x: x + 1,
        verifier_fn=lambda fn: fn(2) == 4,
    )
    assert rej["promoted"] is False

    # Verified sweet_spot candidate promotes and serves cascade
    acc = portfolio.register_candidate(
        "verified_sweet",
        tier="sweet_spot",
        capabilities=("factor",),
        solver_fn=lambda x: x * 2,
        verifier_fn=lambda fn: fn(2) == 4,
    )
    assert acc["promoted"] is True
    res = portfolio.solve_with_cascade("factor", 21)
    assert res["ok"] is True
    assert res["value"] == 42
    assert res["tier"] == "sweet_spot"
    assert res["degraded"] is True


def test_cegar_mutator_and_wired_modules(tmp_path: Path):
    cegar = ConstraintGuidedMutator.cegar_refine(
        "def f(x):\n    return 0\n",
        candidate_transforms=[lambda _: "def f(x):\n    return x + 1\n"],
        predicate=lambda src: ("x + 1" in src, "missing_increment"),
    )
    assert cegar["ok"] is True
    assert cegar["iterations"] == 2

    ranked = deliberate_and_rank(
        [
            {"id": "h1", "expected_gain": 0.4, "stakes": 1.0, "novelty": 0.5},
            {"id": "h2", "expected_gain": 0.8, "stakes": 2.0, "novelty": 0.9},
        ],
        depth=4,
    )
    assert ranked["ok"] is True
    assert ranked["best"]["id"] == "h2"

    orch = orchestrate_with_guardrails(
        {"absolute_peak": lambda: "peak_ok", "good_enough": lambda: "fallback"},
        ood_baseline=[1.0, 1.0, 1.0, 1.0],
        scalar_signal=1.0,
        heuristic_scores=[0.9, 0.92],
    )
    assert orch["ok"] is True
    assert orch["value"] == "peak_ok"

    fused = fuse_world_observations(
        [{"key": "flux", "value": 0.5, "source": "sim", "observed_at_epoch": 100.0, "ttl_seconds": 60.0}],
        now_epoch=110.0,
    )
    assert fused["all_known"] is True

    vault = VaultRouter(tmp_path)
    filed = vault.route(
        {
            "kind": "benchmark",
            "title": "Bounded solver result",
            "summary": "Verified optimality gap 0.0",
            "verification_passed": True,
            "reproducibility_score": 0.95,
            "novelty_score": 0.7,
            "engineering_readiness": 0.9,
            "verification_coverage": "exact_verified",
            "bounds": BoundsTracker(lower_bound=1.0, upper_bound=1.0).to_dict(),
        },
        cycle=1,
    )
    assert filed["status"] == "filed"

    ledger = tmp_path / "cycle_telemetry.jsonl"
    record_precision_telemetry(
        cycle=1,
        tier_used="absolute_peak",
        coverage="exact_verified",
        bounds={"optimality_gap": 0.0},
        ledger_path=ledger,
    )
    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line]
    assert lines[0]["record_type"] == "precision_telemetry"
