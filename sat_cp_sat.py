"""Demand-triggered SAT / CP-SAT task family for SASK v2.0-autonomy.

Runs real propositional SAT tasks through ``python-sat`` (``pysat``) and real
finite-domain constraint tasks through ``ortools`` CP-SAT when those optional
free/open-source packages are installed. Unavailable backends return honest
``out_of_fragment`` with ``unavailable: true`` and ``ceiling_reason:
missing_backend``; no result is fabricated.

The runner writes a trace under ``data/traces/sat_cp_sat.jsonl``, ingests it
through the harvester with seed origin tagging, reruns translation parity,
reconciles optional-package gaps in ``state/solver_gaps.json``, and cross-checks
SAT/CP-SAT agreement on a shared small formula when both backends are present.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from atomic_state import atomic_write_json, atomic_write_text
import ceiling_contract
import solver_registry

ROOT = Path(__file__).resolve().parent
TRACE_RELATIVE = Path("data") / "traces" / "sat_cp_sat.jsonl"

TASKS: List[Dict[str, Any]] = [
    {
        "id": "sat_cnf_small_sat",
        "backend": "python-sat",
        "domain": "boolean",
        "variant": "cnf_sat",
        "kind": "cnf_sat",
        "clauses": [[1, 2], [-1, 2], [1, -2]],
        "family": "cnf_sat",
    },
    {
        "id": "sat_cnf_small_unsat",
        "backend": "python-sat",
        "domain": "logic",
        "variant": "cnf_sat",
        "kind": "cnf_sat",
        "clauses": [[1], [-1]],
        "family": "cnf_sat",
    },
    {
        "id": "cp_sat_linear_entailed",
        "backend": "ortools",
        "domain": "constraint",
        "variant": "cp_sat",
        "kind": "cp_sat",
        "bounds": {"x": [0, 10], "y": [0, 10]},
        "constraints": ["x + y == 10", "x - y == 2"],
        "claim": "x == 6",
        "family": "cp_sat",
    },
    {
        "id": "cp_sat_linear_refuted",
        "backend": "ortools",
        "domain": "constraint",
        "variant": "cp_sat",
        "kind": "cp_sat",
        "bounds": {"x": [0, 10], "y": [0, 10]},
        "constraints": ["x + y == 10", "x - y == 2"],
        "claim": "x == 5",
        "family": "cp_sat",
    },
    {
        "id": "cp_sat_ilp_identity",
        "backend": "ortools",
        "domain": "optimization",
        "variant": "integer_linear",
        "kind": "cp_sat",
        "bounds": {"x": [0, 10], "y": [0, 10]},
        "constraints": ["x + 2 * y == 7"],
        "claim": "x + 2 * y == 7",
        "family": "integer_linear",
    },
    {
        "id": "cp_sat_ilp_refuted",
        "backend": "ortools",
        "domain": "optimization",
        "variant": "integer_linear",
        "kind": "cp_sat",
        "bounds": {"x": [0, 10], "y": [0, 10]},
        "constraints": ["x + 2 * y == 7"],
        "claim": "x == 3",
        "family": "integer_linear",
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def evaluate_cnf(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Solve a CNF SAT instance with python-sat; prove satisfiability + witness."""
    try:
        from pysat.solvers import Solver
    except ImportError as exc:
        return {
            "outcome": "out_of_fragment",
            "unavailable": True,
            "reason": f"optional_import_missing:{getattr(exc, 'name', 'pysat')}",
        }
    clauses = [[int(lit) for lit in clause] for clause in (task.get("clauses") or [])]
    try:
        with Solver(name="minisat22", bootstrap_with=clauses) as solver:
            satisfiable = bool(solver.solve())
            model = solver.get_model() if satisfiable else None
    except Exception as exc:
        return {
            "outcome": "out_of_fragment",
            "reason": f"evaluation_error:{type(exc).__name__}",
        }
    if satisfiable:
        positive = {int(lit) for lit in (model or []) if int(lit) > 0}
        return {
            "outcome": "proved",
            "witness": {"model_true_vars": sorted(positive)},
            "solver": "python-sat",
        }
    return {
        "outcome": "disproved_with_counterexample",
        "counterexample": {"unsat": True, "clauses": clauses},
        "solver": "python-sat",
    }


def _cp_int_expr(expr: str, variables: Dict[str, Any], model: Any) -> int:
    """Evaluate a bounded linear integer expression from a CP-SAT solution."""
    import ast

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, int):
            return node.value
        if isinstance(node, ast.Name):
            return int(model.Value(variables[node.id]))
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
        raise ValueError(f"unsupported integer expression node: {type(node).__name__}")

    return visit(ast.parse(expr, mode="eval"))


def evaluate_cp_sat(task: Mapping[str, Any]) -> Dict[str, Any]:
    """Prove or refute a claim over finite-domain integer constraints."""
    try:
        from ortools.sat.python import cp_model
    except ImportError as exc:
        return {
            "outcome": "out_of_fragment",
            "unavailable": True,
            "reason": f"optional_import_missing:{getattr(exc, 'name', 'ortools')}",
        }
    bounds = task.get("bounds") or {}
    variables = {}
    model = cp_model.CpModel()
    try:
        for name, bound in bounds.items():
            low, high = int(bound[0]), int(bound[1])
            variables[str(name)] = model.NewIntVar(low, high, str(name))

        def _constraint(expr: str) -> Any:
            import ast

            return eval(  # noqa: S307 - repo-owned deterministic task expressions
                expr.replace("==", " == "),
                {"__builtins__": {}},
                dict(variables),
            )

        for expr in task.get("constraints") or []:
            left, right = str(expr).split("==", 1)
            model.Add(_constraint(left) == _constraint(right))
        claim = str(task.get("claim") or "")
        claim_left, claim_right = claim.split("==", 1)
        model.Add(_constraint(claim_left) != _constraint(claim_right))
    except Exception as exc:
        return {
            "outcome": "out_of_fragment",
            "reason": f"model_build_error:{type(exc).__name__}",
        }
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 5.0
    status = solver.Solve(model)
    if status == cp_model.OPTIMAL or status == cp_model.FEASIBLE:
        witness = {name: int(solver.Value(var)) for name, var in variables.items()}
        return {
            "outcome": "disproved_with_counterexample",
            "counterexample": witness,
            "solver": "ortools-cp-sat",
        }
    if status == cp_model.INFEASIBLE:
        return {
            "outcome": "proved",
            "witness": {"claim": claim, "constraints": list(task.get("constraints") or [])},
            "solver": "ortools-cp-sat",
        }
    return {
        "outcome": "timeout" if status == cp_model.UNKNOWN else "unknown_undecidable",
        "reason": f"cp_sat_status:{solver.StatusName(status)}",
    }


DEFAULT_EVALUATORS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "python-sat": evaluate_cnf,
    "ortools": evaluate_cp_sat,
}


def run_tasks(
    repo_root: Optional[Path | str] = None,
    *,
    tasks: Optional[Sequence[Mapping[str, Any]]] = None,
    evaluators: Optional[Mapping[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
    available: Optional[Mapping[str, bool]] = None,
    cycle: int = 0,
    dry_run: bool = False,
    record_parity: bool = True,
) -> Dict[str, Any]:
    """Run SAT/CP-SAT tasks, harvest, update parity, and reconcile gaps."""
    root = Path(repo_root) if repo_root is not None else ROOT
    selected = [dict(t) for t in (tasks if tasks is not None else TASKS)]
    table = dict(DEFAULT_EVALUATORS)
    if evaluators:
        table.update(evaluators)
    snapshot = solver_registry.snapshot()
    registry_available = {
        str(entry.get("name")): bool(entry.get("available"))
        for entry in (snapshot.get("backends") or [])
    }
    records: List[Dict[str, Any]] = []
    by_backend: Dict[str, int] = {}
    outcome_counts: Dict[str, int] = {}
    unavailable_backends: List[str] = []
    ceiling_counts: Dict[str, int] = {}
    for task in selected:
        backend = str(task.get("backend") or "")
        is_available = (
            bool(available.get(backend, False))
            if available is not None and backend in available
            else bool(registry_available.get(backend, False))
        )
        if evaluators is not None and backend in evaluators and available is None:
            is_available = True
        entry = solver_registry.get_backend(backend) or {}
        base = {
            "record_type": "sat_cp_sat_task",
            "seeded": True,
            "signal_origin": "seed",
            "seed_version": 1,
            "id": task.get("id"),
            "prompt": task.get("id"),
            "domain": task.get("domain"),
            "variant": task.get("variant"),
            "language_or_solver": entry.get("language_or_solver", backend),
            "logic_system": entry.get("logic_system", "declared backend"),
            "axioms": entry.get("axioms", ["classical_logic"]),
            "domain_assumptions": entry.get("domain_assumptions", []),
            "trusted_base": entry.get("trusted_base", backend),
            "maturity_tier": entry.get("maturity_tier", "stable"),
            "backend": backend,
            "task_family": task.get("family"),
            "cycle": int(cycle),
        }
        if not is_available:
            result = {
                "outcome": "out_of_fragment",
                "unavailable": True,
                "ceiling_reason": "missing_backend",
                "reason": "backend_unavailable",
            }
            if backend not in unavailable_backends:
                unavailable_backends.append(backend)
        else:
            try:
                result = dict(table[backend](task) or {})
            except Exception as exc:  # pragma: no cover - defensive
                result = {
                    "outcome": "out_of_fragment",
                    "reason": f"evaluation_error:{type(exc).__name__}",
                }
        result = ceiling_contract.apply_ceiling(
            result, backend_available=is_available, backend=backend
        )
        record = {**base, **result}
        records.append(record)
        by_backend[backend] = by_backend.get(backend, 0) + 1
        outcome = str(result.get("outcome") or "out_of_fragment")
        outcome_counts[outcome] = outcome_counts.get(outcome, 0) + 1
        reason = result.get("ceiling_reason")
        if reason:
            ceiling_counts[str(reason)] = ceiling_counts.get(str(reason), 0) + 1

    trace = root / TRACE_RELATIVE
    if not dry_run:
        trace.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(
            trace,
            "\n".join(
                json.dumps(r, sort_keys=True, separators=(",", ":"), default=str)
                for r in records
            )
            + ("\n" if records else ""),
        )
    harvest: Dict[str, Any] = {}
    try:
        from data_harvester import Harvester

        harvest = Harvester(root, dry_run=dry_run).harvest(stream_paths=[trace])
    except Exception:
        harvest = {}
    parity: Dict[str, Any] = {}
    sat_cp_sat_parity: Dict[str, Any] = {}
    if record_parity:
        try:
            import translation_parity

            parity = translation_parity.run_parity_checks(root, record=not dry_run)
        except Exception:
            parity = {}
        sat_cp_sat_parity = cross_check_sat_cp_sat(
            available=available,
            evaluators=evaluators,
        )
        if not dry_run and parity:
            report_path = root / "state" / "translation_parity.json"
            merged = dict(parity)
            merged["sat_cp_sat_parity"] = sat_cp_sat_parity
            merged["updated_at"] = _utc_now()
            if sat_cp_sat_parity.get("translation_semantic_mismatch"):
                merged["translation_semantic_mismatch"] = True
                merged["ok"] = False
            atomic_write_json(report_path, merged, indent=2, sort_keys=True)
            parity = merged
    gap_update: Dict[str, Any] = {}
    try:
        import solver_factory

        if available is None and evaluators is None:
            gap_update = solver_factory.reconcile_gaps(root, dry_run=dry_run)
        else:
            gap_update = {"skipped": "injected_evaluators"}
    except Exception:
        gap_update = {}
    return {
        "ok": True,
        "trace": TRACE_RELATIVE.as_posix(),
        "tasks_selected": len(records),
        "tasks_available": sum(1 for r in records if not r.get("unavailable")),
        "by_backend": by_backend,
        "outcomes": outcome_counts,
        "ceiling_reasons": ceiling_counts,
        "unavailable_backends": unavailable_backends,
        "harvest": harvest,
        "translation_semantic_mismatch": bool(
            parity.get("translation_semantic_mismatch", False) if parity else False
        ),
        "sat_cp_sat_parity": sat_cp_sat_parity,
        "gap_update": gap_update,
        "dry_run": dry_run,
    }


def _shared_formula_verdicts(
    *,
    available: Optional[Mapping[str, bool]] = None,
    evaluators: Optional[Mapping[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Compare SAT and CP-SAT on the same two tiny satisfiability formulas."""
    snapshot = solver_registry.snapshot()
    registry_available = {
        str(entry.get("name")): bool(entry.get("available"))
        for entry in (snapshot.get("backends") or [])
    }
    avail = dict(registry_available)
    if available:
        avail.update({str(k): bool(v) for k, v in available.items()})
    table = dict(DEFAULT_EVALUATORS)
    if evaluators:
        table.update(evaluators)
    formulas = [
        {
            "id": "shared_formula_sat",
            "clauses": [[1, 2], [-1, 2], [1, -2]],
            "expected_satisfiable": True,
        },
        {
            "id": "shared_formula_unsat",
            "clauses": [[1], [-1]],
            "expected_satisfiable": False,
        },
    ]
    checks: List[Dict[str, Any]] = []
    mismatches: List[str] = []
    for formula in formulas:
        sat_result: Dict[str, Any]
        cp_result: Dict[str, Any]
        if "python-sat" in table and avail.get("python-sat"):
            sat_result = table["python-sat"](formula)
        else:
            sat_result = {
                "outcome": "out_of_fragment",
                "unavailable": True,
                "ceiling_reason": "missing_backend",
            }
        if "ortools" in table and avail.get("ortools"):
            # Encode the same CNF in CP-SAT boolean variables.
            try:
                cp_result = _evaluate_cnf_with_cp_sat(formula)
            except Exception as exc:
                cp_result = {
                    "outcome": "out_of_fragment",
                    "reason": f"cross_check_error:{type(exc).__name__}",
                }
        else:
            cp_result = {
                "outcome": "out_of_fragment",
                "unavailable": True,
                "ceiling_reason": "missing_backend",
            }
        verdicts: Dict[str, str] = {}
        for name, result in (("python-sat", sat_result), ("ortools", cp_result)):
            if result.get("unavailable") or result.get("outcome") in (
                "out_of_fragment",
                "unknown_undecidable",
                "timeout",
            ):
                continue
            verdicts[name] = (
                "sat" if result.get("outcome") == "proved" else "unsat"
            )
        mismatch = len(set(verdicts.values())) > 1
        if mismatch:
            mismatches.append(formula["id"])
        checks.append(
            {
                "id": formula["id"],
                "expected_satisfiable": formula["expected_satisfiable"],
                "verdicts": verdicts,
                "consistent": not mismatch,
                "mismatch": mismatch,
                "reason": "translation_semantic_mismatch" if mismatch else "consistent",
            }
        )
    return {
        "checked_backends": [
            name
            for name in ("python-sat", "ortools")
            if avail.get(name) and name in table
        ],
        "checks": checks,
        "mismatches": mismatches,
        "translation_semantic_mismatch": bool(mismatches),
        "ok": not mismatches,
    }


def _evaluate_cnf_with_cp_sat(formula: Mapping[str, Any]) -> Dict[str, Any]:
    from ortools.sat.python import cp_model

    clauses = [[int(lit) for lit in clause] for clause in (formula.get("clauses") or [])]
    model = cp_model.CpModel()
    var_ids = sorted({abs(lit) for clause in clauses for lit in clause})
    variables = {var_id: model.NewBoolVar(f"v{var_id}") for var_id in var_ids}
    for clause in clauses:
        literals = []
        for lit in clause:
            var = variables[abs(lit)]
            literals.append(var if lit > 0 else var.Not())
        model.AddBoolOr(literals)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 5.0
    status = solver.Solve(model)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return {"outcome": "proved", "solver": "ortools-cp-sat"}
    if status == cp_model.INFEASIBLE:
        return {
            "outcome": "disproved_with_counterexample",
            "counterexample": {"unsat": True},
            "solver": "ortools-cp-sat",
        }
    return {"outcome": "unknown_undecidable", "reason": "cp_sat_unknown"}


def cross_check_sat_cp_sat(
    *,
    available: Optional[Mapping[str, bool]] = None,
    evaluators: Optional[Mapping[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    return _shared_formula_verdicts(available=available, evaluators=evaluators)
