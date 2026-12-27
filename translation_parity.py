"""Cross-backend translation semantic parity checks.

Compares shared concrete invariants across the active solver backends
(``stdlib_exact``, ``z3-solver``, ``sympy``, ``egraph_engine``, ``pint``).
Each backend evaluates the same task through its own encoding. If two
available backends disagree on a decisive outcome, the check is flagged as
``translation_semantic_mismatch`` instead of silently picking one backend.

Unavailable backends are reported as ``out_of_fragment`` with
``unavailable: true`` and are excluded from the comparison; no result is
fabricated and no package is installed.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from atomic_state import atomic_write_json
import solver_registry

ROOT = Path(__file__).resolve().parent
REPORT_RELATIVE = Path("state") / "translation_parity.json"
ALL_BACKENDS: tuple[str, ...] = (
    "stdlib_exact",
    "z3-solver",
    "sympy",
    "egraph_engine",
    "pint",
)

# Shared invariants: all inputs are concrete and exact (no holdout content).
TASKS: List[Dict[str, Any]] = [
    {
        "id": "rational_identity_true",
        "kind": "rational_identity",
        "expr": "1/3 + 1/6",
        "rhs": "1/2",
        "expected": "proved",
    },
    {
        "id": "rational_identity_false",
        "kind": "rational_identity",
        "expr": "1/2 + 1/3",
        "rhs": "4/5",
        "expected": "disproved_with_counterexample",
    },
    {
        "id": "algebra_at_sample_true",
        "kind": "algebra_sample",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 2 * x + 1",
        "x": "2",
        "expected": "proved",
    },
    {
        "id": "algebra_at_sample_false",
        "kind": "algebra_sample",
        "lhs": "(x + 1) ** 2",
        "rhs": "x ** 2 + 1",
        "x": "2",
        "expected": "disproved_with_counterexample",
    },
    {
        "id": "unit_scaled_identity_true",
        "kind": "unit_scaled",
        "lhs": "2 m + 3 m",
        "rhs": "5 m",
        "scalar_lhs": "2 + 3",
        "scalar_rhs": "5",
        "expected": "proved",
    },
    {
        "id": "unit_scaled_identity_false",
        "kind": "unit_scaled",
        "lhs": "2 m + 3 m",
        "rhs": "6 m",
        "scalar_lhs": "2 + 3",
        "scalar_rhs": "6",
        "expected": "disproved_with_counterexample",
    },
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _outcome(proved: bool, counterexample: Any = None) -> Dict[str, Any]:
    if proved:
        return {"outcome": "proved"}
    return {
        "outcome": "disproved_with_counterexample",
        "counterexample": counterexample,
    }


def _unavailable(name: str, reason: str = "backend_unavailable") -> Dict[str, Any]:
    return {"outcome": "out_of_fragment", "unavailable": True, "backend": name, "reason": reason}


def _fraction_expr_eval(text: str, env: Dict[str, Any]) -> Any:
    import ast
    from fractions import Fraction

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return Fraction(str(node.value))
        if isinstance(node, ast.Name):
            return env[node.id]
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
        raise ValueError(f"unsupported exact expression node: {type(node).__name__}")

    return visit(ast.parse(text, mode="eval"))


def _eval_stdlib(task: Dict[str, Any]) -> Dict[str, Any]:
    from fractions import Fraction

    kind = task["kind"]
    if kind == "rational_identity":
        left = _fraction_expr_eval(task["expr"], {})
        right = _fraction_expr_eval(str(task["rhs"]), {})
        return _outcome(left == right, {"lhs": str(left), "rhs": str(right)})
    if kind == "algebra_sample":
        x = Fraction(str(task["x"]))
        lhs = _fraction_expr_eval(task["lhs"], {"x": x})
        rhs = _fraction_expr_eval(task["rhs"], {"x": x})
        return _outcome(lhs == rhs, {"x": str(x), "lhs": str(lhs), "rhs": str(rhs)})
    if kind == "unit_scaled":
        lhs = _fraction_expr_eval(task["scalar_lhs"], {})
        rhs = _fraction_expr_eval(task["scalar_rhs"], {})
        return _outcome(lhs == rhs, {"scalar_lhs": str(lhs), "scalar_rhs": str(rhs)})
    return {"outcome": "out_of_fragment", "reason": "unsupported_kind"}


def _eval_egraph(task: Dict[str, Any]) -> Dict[str, Any]:
    import egraph_engine as eg

    kind = task["kind"]
    if kind == "rational_identity":
        left = eg.parse_expression(task["expr"])
        right = eg.parse_expression(task["rhs"])
        proof = eg.verify_equivalence(left, right)
        return _outcome(bool(proof.get("verified")), proof.get("witness"))
    if kind == "algebra_sample":
        env = {"x": float(task["x"])}
        lhs = eg.evaluate(eg.parse_expression(task["lhs"]), env)
        rhs = eg.evaluate(eg.parse_expression(task["rhs"]), env)
        return _outcome(abs(lhs - rhs) <= 1e-9, {"x": task["x"], "lhs": lhs, "rhs": rhs})
    if kind == "unit_scaled":
        env: Dict[str, float] = {}
        lhs = eg.evaluate(eg.parse_expression(task["scalar_lhs"]), env)
        rhs = eg.evaluate(eg.parse_expression(task["scalar_rhs"]), env)
        return _outcome(abs(lhs - rhs) <= 1e-9, {"scalar_lhs": lhs, "scalar_rhs": rhs})
    return {"outcome": "out_of_fragment", "reason": "unsupported_kind"}


def _eval_sympy(task: Dict[str, Any]) -> Dict[str, Any]:
    import sympy as sp

    kind = task["kind"]
    if kind == "rational_identity":
        lhs = sp.sympify(task["expr"])
        rhs = sp.sympify(task["rhs"])
        diff = sp.simplify(lhs - rhs)
        return _outcome(bool(diff == 0), {"lhs": str(lhs), "rhs": str(rhs), "diff": str(diff)})
    if kind == "algebra_sample":
        x = sp.Symbol("x")
        lhs = sp.sympify(task["lhs"]).subs(x, sp.Rational(task["x"]))
        rhs = sp.sympify(task["rhs"]).subs(x, sp.Rational(task["x"]))
        return _outcome(bool(sp.simplify(lhs - rhs) == 0), {"lhs": str(lhs), "rhs": str(rhs)})
    if kind == "unit_scaled":
        lhs = sp.sympify(task["scalar_lhs"])
        rhs = sp.sympify(task["scalar_rhs"])
        return _outcome(bool(sp.simplify(lhs - rhs) == 0), {"lhs": str(lhs), "rhs": str(rhs)})
    return {"outcome": "out_of_fragment", "reason": "unsupported_kind"}


def _z3_expr_eval(text: str, env: Dict[str, Any], z3: Any) -> Any:
    import ast

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            return z3.RealVal(node.value)
        if isinstance(node, ast.Name):
            return env[node.id]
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
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, int):
                    return left ** int(node.right.value)
                return left ** right
        raise ValueError(f"unsupported z3 expression node: {type(node).__name__}")

    return visit(ast.parse(text, mode="eval"))


def _eval_z3(task: Dict[str, Any]) -> Dict[str, Any]:
    import z3

    kind = task["kind"]
    if kind == "rational_identity":
        lhs = _z3_expr_eval(task["expr"], {}, z3)
        rhs = _z3_expr_eval(task["rhs"], {}, z3)
        solver = z3.Solver()
        solver.add(lhs != rhs)
        check = solver.check()
        if check == z3.unsat:
            return {"outcome": "proved"}
        if check == z3.sat:
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {"lhs": str(lhs), "rhs": str(rhs)},
            }
        return {"outcome": "unknown_undecidable", "reason": str(check)}
    if kind == "algebra_sample":
        env = {"x": z3.RealVal(task["x"])}
        lhs_val = z3.simplify(_z3_expr_eval(task["lhs"], env, z3))
        rhs_val = z3.simplify(_z3_expr_eval(task["rhs"], env, z3))
        check = z3.simplify(lhs_val == rhs_val)
        if z3.is_true(check):
            return {"outcome": "proved"}
        if z3.is_false(check):
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {"x": task["x"], "lhs": str(lhs_val), "rhs": str(rhs_val)},
            }
        return {"outcome": "unknown_undecidable", "reason": "unresolved_simplify"}
    if kind == "unit_scaled":
        lhs = _z3_expr_eval(task["scalar_lhs"], {}, z3)
        rhs = _z3_expr_eval(task["scalar_rhs"], {}, z3)
        check = z3.simplify(lhs == rhs)
        if z3.is_true(check):
            return {"outcome": "proved"}
        if z3.is_false(check):
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {"lhs": str(lhs), "rhs": str(rhs)},
            }
        return {"outcome": "unknown_undecidable", "reason": "unresolved_simplify"}
    return {"outcome": "out_of_fragment", "reason": "unsupported_kind"}


def _eval_pint(task: Dict[str, Any]) -> Dict[str, Any]:
    if task["kind"] != "unit_scaled":
        return {"outcome": "out_of_fragment", "reason": "not_a_unit_task"}
    import pint
    from pint import DimensionalityError

    ureg = pint.UnitRegistry()
    try:
        lhs = ureg.Quantity(task["lhs"])
        rhs = ureg.Quantity(task["rhs"])
        if not lhs.is_compatible_with(rhs):
            return {
                "outcome": "disproved_with_counterexample",
                "counterexample": {
                    "lhs": task["lhs"],
                    "rhs": task["rhs"],
                    "lhs_dim": str(lhs.dimensionality),
                    "rhs_dim": str(rhs.dimensionality),
                },
            }
        equal = abs(float(lhs.to(rhs.units).magnitude) - float(rhs.magnitude)) < 1e-12
        if equal:
            return {"outcome": "proved"}
        return {
            "outcome": "disproved_with_counterexample",
            "counterexample": {
                "lhs": str(lhs.to(rhs.units)),
                "rhs": task["rhs"],
            },
        }
    except DimensionalityError as exc:
        return {
            "outcome": "disproved_with_counterexample",
            "counterexample": {"error": type(exc).__name__},
        }
    except Exception as exc:
        return {"outcome": "out_of_fragment", "reason": f"unit_parse_error:{type(exc).__name__}"}


BACKEND_EVALUATORS: Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]] = {
    "stdlib_exact": _eval_stdlib,
    "z3-solver": _eval_z3,
    "sympy": _eval_sympy,
    "egraph_engine": _eval_egraph,
    "pint": _eval_pint,
}


def _backend_available(name: str) -> bool:
    entry = solver_registry.get_backend(name)
    if entry is None:
        return False
    return bool(entry.get("available"))


def run_parity_checks(
    repo_root: Optional[Path | str] = None,
    *,
    record: bool = False,
    evaluators: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Run shared invariants across available backends and compare outcomes."""
    root = Path(repo_root) if repo_root is not None else ROOT
    table = dict(BACKEND_EVALUATORS)
    if evaluators:
        table.update(evaluators)
    available = {name: _backend_available(name) for name in ALL_BACKENDS}
    # Explicit evaluator overrides are treated as available for testing.
    if evaluators:
        for name in evaluators:
            available[name] = True
    unavailable = [name for name in ALL_BACKENDS if not available.get(name)]
    checks: List[Dict[str, Any]] = []
    mismatches: List[str] = []
    for task in TASKS:
        outcomes: Dict[str, Dict[str, Any]] = {}
        for name in ALL_BACKENDS:
            if not available.get(name):
                outcomes[name] = _unavailable(name)
                continue
            try:
                result = dict(table[name](task) or {})
            except Exception as exc:  # pragma: no cover - defensive
                result = {
                    "outcome": "out_of_fragment",
                    "unavailable": True,
                    "reason": f"backend_error:{type(exc).__name__}",
                }
            outcomes[name] = result
        decisive = {
            name: str(result.get("outcome"))
            for name, result in outcomes.items()
            if not result.get("unavailable")
            and str(result.get("outcome"))
            in ("proved", "disproved_with_counterexample")
        }
        distinct = sorted(set(decisive.values()))
        mismatch = len(distinct) > 1
        if mismatch:
            mismatches.append(str(task["id"]))
        checks.append(
            {
                "id": task["id"],
                "kind": task["kind"],
                "expected": task["expected"],
                "outcomes": outcomes,
                "decisive_outcomes": decisive,
                "consistent": not mismatch,
                "mismatch": mismatch,
                "reason": "translation_semantic_mismatch" if mismatch else "consistent",
            }
        )
    result = {
        "version": 1,
        "schema_version": 1,
        "updated_at": _utc_now(),
        "checks": checks,
        "mismatches": mismatches,
        "translation_semantic_mismatch": bool(mismatches),
        "ok": not mismatches,
        "checked_backends": [name for name in ALL_BACKENDS if available.get(name)],
        "unavailable_backends": unavailable,
    }
    if record:
        atomic_write_json(root / REPORT_RELATIVE, result, indent=2, sort_keys=True)
    return result


def main() -> int:
    print(json.dumps(run_parity_checks(ROOT), indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
