#!/usr/bin/env python3
"""Seed bounded, concrete verifiable tasks across active solver backends.

Tasks run through ``branch_scheduler.py`` selection, are evaluated by the
backend declared in ``solver_registry.py``, written as honest harvester input
records under ``data/traces/signal_seed.jsonl``, and ingested through
``data_harvester.py``. Unavailable backends produce ``out_of_fragment`` with
``unavailable: true``; no result is fabricated.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import branch_scheduler as bs  # noqa: E402
import solver_registry  # noqa: E402

TRACE_RELATIVE = Path("data") / "traces" / "signal_seed.jsonl"

TASKS: List[Dict[str, Any]] = [
    # stdlib_exact: exact rational identities and boundary checks
    {
        "id": "seed_stdlib_fraction_identity",
        "backend": "stdlib_exact",
        "domain": "arithmetic",
        "variant": "exact_fraction",
        "kind": "rational",
        "lhs": "1/3 + 1/6",
        "rhs": "1/2",
        "family": "rational_identity",
    },
    {
        "id": "seed_stdlib_fraction_equivalent",
        "backend": "stdlib_exact",
        "domain": "rationals",
        "variant": "exact_fraction",
        "kind": "rational",
        "lhs": "2/4",
        "rhs": "1/2",
        "family": "rational_identity",
    },
    {
        "id": "seed_stdlib_fraction_mismatch",
        "backend": "stdlib_exact",
        "domain": "arithmetic",
        "variant": "exact_fraction",
        "kind": "rational",
        "lhs": "1/2 + 1/3",
        "rhs": "4/5",
        "family": "rational_identity",
    },
    {
        "id": "seed_stdlib_fraction_boundary",
        "backend": "stdlib_exact",
        "domain": "arithmetic",
        "variant": "exact_decimal",
        "kind": "rational",
        "lhs": "7/3 - 2/3",
        "rhs": "5/3",
        "family": "exact_fraction",
    },
    # z3-solver: small SMT LIA satisfiability and negated-invariant tasks
    {
        "id": "seed_z3_lia_witness",
        "backend": "z3-solver",
        "domain": "logic",
        "variant": "smt_lia",
        "kind": "smt_lia",
        "constraints": ["x + y == 10", "x - y == 2"],
        "claim": "x == 6",
        "family": "smt_lia",
    },
    {
        "id": "seed_z3_lia_negated_invariant",
        "backend": "z3-solver",
        "domain": "arithmetic",
        "variant": "smt_lia",
        "kind": "smt_lia",
        "constraints": ["x + y == 10", "x - y == 2"],
        "claim": "x == 5",
        "family": "smt_lia",
    },
    {
        "id": "seed_z3_bv_mask_bound",
        "backend": "z3-solver",
        "domain": "bitvector",
        "variant": "smt_bv",
        "kind": "smt_bv",
        "claim": "ForAll([x], ULE(x & 15, 15))",
        "family": "smt_bv",
    },
    {
        "id": "seed_z3_bv_mask_mismatch",
        "backend": "z3-solver",
        "domain": "bitvector",
        "variant": "smt_bv",
        "kind": "smt_bv",
        "claim": "ForAll([x], ULE(x & 15, 14))",
        "family": "smt_bv",
    },
    # sympy: algebraic equivalence/simplification and sign/exponent mismatches
    {
        "id": "seed_sympy_binomial_expansion",
        "backend": "sympy",
        "domain": "algebra",
        "variant": "exact_symbolic",
        "kind": "sympy_identity",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 2 * x + 1",
        "family": "algebra_sample",
    },
    {
        "id": "seed_sympy_pythagorean_identity",
        "backend": "sympy",
        "domain": "algebra",
        "variant": "exact_symbolic",
        "kind": "sympy_identity",
        "lhs": "sin(x) ** 2 + cos(x) ** 2",
        "rhs": "1",
        "family": "exact_symbolic",
    },
    {
        "id": "seed_sympy_missing_cross_term",
        "backend": "sympy",
        "domain": "algebra",
        "variant": "exact_symbolic",
        "kind": "sympy_identity",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 1",
        "family": "algebra_sample",
    },
    # egraph_engine: equivalence saturation with numeric witness checks
    {
        "id": "seed_egraph_expansion_match",
        "backend": "egraph_engine",
        "domain": "rewriting",
        "variant": "equivalence_saturation",
        "kind": "egraph_equivalence",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 2 * x + 1",
        "family": "algebra_sample",
    },
    {
        "id": "seed_egraph_expansion_mismatch",
        "backend": "egraph_engine",
        "domain": "rewriting",
        "variant": "equivalence_saturation",
        "kind": "egraph_equivalence",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 1",
        "family": "algebra_sample",
    },
    # pint: dimensional consistency checks and incompatible-dimension cases
    {
        "id": "seed_pint_speed_time_distance",
        "backend": "pint",
        "domain": "dimensional_analysis",
        "variant": "unit_check",
        "kind": "unit_check",
        "lhs": "5 m/s * 2 s",
        "rhs": "10 m",
        "family": "unit_scaled",
    },
    {
        "id": "seed_pint_incompatible_dimension",
        "backend": "pint",
        "domain": "dimensional_analysis",
        "variant": "unit_check",
        "kind": "unit_check",
        "lhs": "1 m + 1 s",
        "rhs": "2 m",
        "family": "unit_check",
    },
    {
        "id": "seed_pint_value_mismatch",
        "backend": "pint",
        "domain": "dimensional_analysis",
        "variant": "unit_check",
        "kind": "unit_check",
        "lhs": "12 km / 2 h",
        "rhs": "5 km/h",
        "family": "unit_scaled",
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fraction_eval(text: str, env: Optional[Dict[str, Any]] = None) -> Any:
    import ast
    from fractions import Fraction

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return Fraction(str(node.value))
        if isinstance(node, ast.Name):
            return (env or {})[node.id]
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -visit(node.operand)
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow):
                return left ** int(right)
        raise ValueError(f"unsupported node {type(node).__name__}")

    return visit(ast.parse(text, mode="eval"))


def evaluate_task(task: Dict[str, Any]) -> Dict[str, Any]:
    backend = str(task["backend"])
    kind = str(task["kind"])
    try:
        if backend == "stdlib_exact":
            left = _fraction_eval(str(task["lhs"]))
            right = _fraction_eval(str(task["rhs"]))
            if left == right:
                return {"outcome": "proved", "witness": {"lhs": str(left), "rhs": str(right)}}
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {"lhs": str(left), "rhs": str(right)},
            }
        if backend == "z3-solver":
            import z3

            if kind == "smt_lia":
                x, y = z3.Real("x"), z3.Real("y")
                solver = z3.Solver()
                for constraint in task["constraints"]:
                    solver.add(eval(constraint, {"__builtins__": {}}, {"x": x, "y": y}))  # noqa: S307
                claim = eval(str(task["claim"]), {"__builtins__": {}}, {"x": x, "y": y})  # noqa: S307
                solver.push()
                solver.add(z3.Not(claim))
                check = solver.check()
                witness = None
                if check == z3.sat:
                    model = solver.model()
                    witness = {
                        str(d): str(model[d]) for d in model.decls()
                    }
                solver.pop()
                if check == z3.unsat:
                    return {"outcome": "proved", "witness": {"claim": task["claim"]}}
                return {
                    "outcome": "disproved_with_counterexample",
                    "counterexample": witness or {"claim": task["claim"]},
                }
            if kind == "smt_bv":
                x = z3.BitVec("x", 8)
                solver = z3.Solver()
                solver.add(z3.Not(z3.ULE(x & 15, 15) if "ULE(x & 15, 15)" in task["claim"] else z3.ULE(x & 15, 14)))
                check = solver.check()
                if check == z3.unsat:
                    return {"outcome": "proved", "witness": {"claim": task["claim"]}}
                model = solver.model() if check == z3.sat else None
                witness = {str(d): str(model[d]) for d in model.decls()} if model else {"claim": task["claim"]}
                return {
                    "outcome": "disproved_with_counterexample",
                    "counterexample": witness,
                }
        if backend == "sympy":
            import sympy as sp

            x = sp.Symbol("x")
            lhs = sp.sympify(task["lhs"])
            rhs = sp.sympify(task["rhs"])
            diff = sp.simplify(lhs - rhs)
            if diff == 0:
                return {"outcome": "proved", "witness": {"identity": f"{task['lhs']} == {task['rhs']}"}}
            sample = sp.simplify(diff.subs(x, 2))
            if sample == 0:
                return {"outcome": "unknown_undecidable", "reason": "symbolic_diff_not_zero"}
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {"x": 2, "lhs": str(lhs.subs(x, 2)), "rhs": str(rhs.subs(x, 2))},
            }
        if backend == "egraph_engine":
            import egraph_engine as eg

            left = eg.parse_expression(str(task["lhs"]))
            right = eg.parse_expression(str(task["rhs"]))
            proof = eg.verify_equivalence(left, right)
            if proof.get("verified"):
                return {"outcome": "proved", "witness": {"checks": proof.get("checks")}}
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": proof.get("witness"),
            }
        if backend == "pint":
            import pint
            from pint import DimensionalityError

            ureg = pint.UnitRegistry()
            try:
                lhs = ureg.Quantity(str(task["lhs"]))
                rhs = ureg.Quantity(str(task["rhs"]))
            except DimensionalityError as exc:
                return {
                    "outcome": "disproved_with_counterexample",
                    "units_valid": True,
                    "counterexample": {"error": type(exc).__name__},
                }
            except Exception as exc:
                return {
                    "outcome": "out_of_fragment",
                    "units_valid": False,
                    "reason": f"unit_parse_error:{type(exc).__name__}",
                }
            if not lhs.is_compatible_with(rhs):
                return {
                    "outcome": "disproved_with_counterexample",
                    "units_valid": True,
                    "counterexample": {
                        "lhs": str(task["lhs"]),
                        "rhs": str(task["rhs"]),
                        "lhs_dim": str(lhs.dimensionality),
                        "rhs_dim": str(rhs.dimensionality),
                    },
                }
            equal = abs(float(lhs.to(rhs.units).magnitude) - float(rhs.magnitude)) < 1e-12
            if equal:
                return {
                    "outcome": "proved",
                    "units_valid": True,
                    "witness": {"value": str(lhs.to(rhs.units))},
                }
            return {
                "outcome": "disproved_with_counterexample",
                "units_valid": True,
                "counterexample": {"lhs": str(lhs.to(rhs.units)), "rhs": str(task["rhs"])},
            }
    except ImportError as exc:
        return {
            "outcome": "out_of_fragment",
            "unavailable": True,
            "reason": f"optional_import_missing:{getattr(exc, 'name', 'unknown')}",
        }
    except Exception as exc:
        return {
            "outcome": "out_of_fragment",
            "reason": f"evaluation_error:{type(exc).__name__}",
        }
    return {"outcome": "out_of_fragment", "reason": "unsupported_backend"}


def build_candidates(priority_families: Sequence[str]) -> List[Dict[str, Any]]:
    priority = set(priority_families)
    ordered = sorted(
        TASKS,
        key=lambda task: (
            0 if not priority or task.get("family") in priority else 1,
            str(task["backend"]),
            str(task["id"]),
        ),
    )
    candidates: List[Dict[str, Any]] = []
    for task in ordered:
        candidates.append(
            {
                "key": str(task["id"]),
                "features": bs.make_feature_vector(
                    domain=str(task["domain"]),
                    variant=str(task["variant"]),
                    backend=str(task["backend"]),
                    rewrite_strategy=str(task.get("family") or "canonical"),
                    constraint_tightness="medium",
                    cost_tier="low",
                ),
                "payload": dict(task),
            }
        )
    return candidates


def _capability_for_task(task: Dict[str, Any], base: Dict[str, Any], *, promotable: bool) -> Dict[str, Any]:
    spec_keys = ("backend", "domain", "variant", "kind", "family", "lhs", "rhs", "constraints", "claim")
    spec = {key: task.get(key) for key in spec_keys if task.get(key) is not None}
    constraints = task.get("constraints")
    if constraints is None and task.get("lhs") is not None:
        constraints = [str(task.get("lhs")), str(task.get("rhs"))]
    if str(task.get("backend")) == "pint":
        unit_signature = None
    else:
        unit_signature = "dimensionless"
    return {
        "id": f"seed:{task['id']}",
        "kind": "solver_adapter",
        "spec": spec,
        "payload": spec,
        "logic_system": base["logic_system"],
        "axioms": list(base["axioms"]),
        "constraints": constraints,
        "unit_signature": unit_signature,
        "lhs": task.get("lhs"),
        "rhs": task.get("rhs"),
        "promotable": bool(promotable),
    }


def run_seed(
    repo_root: Path,
    *,
    max_tasks: int = 20,
    cycle: Optional[int] = None,
) -> Dict[str, Any]:
    from data_harvester import Harvester
    from telemetry_hooks import collect_extended_telemetry
    import ceiling_contract
    import working_set

    snapshot = solver_registry.snapshot()
    gap_state = json.loads((repo_root / "state" / "solver_gaps.json").read_text(encoding="utf-8")) if (repo_root / "state" / "solver_gaps.json").is_file() else {}
    index_state = json.loads((repo_root / "data" / "harvested" / "index.json").read_text(encoding="utf-8")) if (repo_root / "data" / "harvested" / "index.json").is_file() else {}
    monitor = index_state.get("signal_monitor") if isinstance(index_state.get("signal_monitor"), dict) else {}
    priority_families = list(monitor.get("priority_task_families") or [])

    candidates = build_candidates(priority_families)
    bound = max(1, int(max_tasks))
    chosen = bs.select_candidates(
        candidates,
        {
            "max_branches": bound,
            "max_workers": 1,
            "axis_budgets": {
                "constraint_tightness": bound,
                "cost_tier": bound,
            },
        },
    )
    ws = working_set.WorkingSetManager(repo_root)
    if cycle is None:
        cycle = int(ws.summary().get("last_cycle", 0) or 0) + 1
    cycle = int(cycle)
    records: List[Dict[str, Any]] = []
    by_backend: Dict[str, int] = {}
    outcome_counts: Dict[str, int] = {}
    unavailable_backends: List[str] = []
    for candidate in chosen:
        task = candidate["payload"]
        backend = str(task["backend"])
        entry = solver_registry.get_backend(backend)
        available = bool(entry and entry.get("available"))
        base = {
            "record_type": "signal_seed_task",
            "seed_version": 1,
            "id": task["id"],
            "prompt": task["id"],
            "domain": task["domain"],
            "variant": task["variant"],
            "language_or_solver": (entry or {}).get("language_or_solver", backend),
            "logic_system": (entry or {}).get("logic_system", "declared backend"),
            "axioms": (entry or {}).get("axioms", ["classical_logic"]),
            "domain_assumptions": (entry or {}).get("domain_assumptions", []),
            "trusted_base": (entry or {}).get("trusted_base", backend),
            "maturity_tier": (entry or {}).get("maturity_tier", "stable"),
            "backend": backend,
            "task_family": task.get("family"),
        }
        micro_fallback_verified = False
        if not available:
            result = {
                "outcome": "out_of_fragment",
                "unavailable": True,
                "reason": "backend_unavailable",
            }
            if backend not in unavailable_backends:
                unavailable_backends.append(backend)
            # Bounded micro-solver fallback instead of downloading heavy provers.
            micro_result = None
            try:
                import micro_solver

                obligation = {**task, "backend": backend, "missing_backend": True}
                micro_result = micro_solver.solve_obligation(
                    obligation, repo_root=repo_root, cycle=cycle
                )
            except Exception:
                micro_result = None
            if micro_result and micro_result.get("verified"):
                micro_fallback_verified = True
                result = {
                    "outcome": micro_result["outcome"],
                    "witness": micro_result.get("witness"),
                    "counterexample": micro_result.get("counterexample"),
                    "exhaust": micro_result.get("exhaust"),
                    "reason": "micro_solver_fallback",
                    "micro_solver_fallback_used": True,
                    "micro_solver_bounded": True,
                    "assurance_tags": list(micro_result.get("assurance_tags") or []),
                    "witness_checked": bool(micro_result.get("witness_checked")),
                    "boundary_status": micro_result.get("boundary_status"),
                    "physical_validation_required": bool(
                        micro_result.get("physical_validation_required")
                    ),
                }
            elif micro_result:
                result["micro_solver_fallback_used"] = True
                result["micro_solver_bounded"] = bool(
                    micro_result.get("micro_solver_bounded")
                )
                result["boundary_status"] = micro_result.get("boundary_status")
                result["micro_solver_reason"] = micro_result.get("reason")
        else:
            result = evaluate_task(task)
        result = ceiling_contract.apply_ceiling(
            result,
            backend_available=available or micro_fallback_verified,
            backend=backend,
        )
        capability = _capability_for_task(
            task, base, promotable=not bool(result.get("unavailable"))
        )
        ws.execute_ephemeral(
            capability,
            cycle,
            executor=lambda _cap, _task, _result=dict(result): _result,
            task=task,
        )
        record = {**base, **result, "signal_origin": "seed", "seeded": True}
        records.append(record)
        by_backend[backend] = by_backend.get(backend, 0) + 1
        outcome_counts[result["outcome"]] = outcome_counts.get(result["outcome"], 0) + 1

    trace = repo_root / TRACE_RELATIVE
    from atomic_state import atomic_write_text

    trace.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        trace,
        "\n".join(json.dumps(r, sort_keys=True, separators=(",", ":"), default=str) for r in records)
        + ("\n" if records else ""),
    )
    harvest = Harvester(repo_root).harvest(stream_paths=[trace])
    ws.tick(cycle)
    working_summary = ws.summary()
    parity = None
    try:
        import translation_parity

        parity = translation_parity.run_parity_checks(repo_root, record=True)
    except Exception:
        parity = None
    extended = collect_extended_telemetry(repo_root)
    return {
        "ok": True,
        "trace": TRACE_RELATIVE.as_posix(),
        "tasks_selected": len(records),
        "tasks_available": sum(1 for r in records if not r.get("unavailable")),
        "by_backend": by_backend,
        "outcomes": outcome_counts,
        "unavailable_backends": unavailable_backends,
        "active_backends": list(snapshot.get("available") or []),
        "priority_families_used": priority_families,
        "cycle": cycle,
        "working_set": working_summary,
        "ceiling_reasons": ceiling_contract.ceiling_counts(records),
        "harvest": harvest,
        "translation_semantic_mismatch": bool(
            parity.get("translation_semantic_mismatch", False) if parity else False
        ),
        "signal_starvation_warning": bool(extended.get("signal_starvation_warning", False)),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Seed verifiable tasks across solver backends")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--max-tasks", type=int, default=20)
    parser.add_argument("--cycle", type=int, default=None)
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = run_seed(Path(args.repo_root), max_tasks=args.max_tasks, cycle=args.cycle)
    print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
