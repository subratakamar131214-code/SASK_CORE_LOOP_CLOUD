"""Constraint / SMT compute adapter (Z3) with graceful degradation."""

from __future__ import annotations

import ast
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .base import (
    ComputeEngine,
    ComputeResult,
    STATUS_FAIL,
    STATUS_SAT,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    STATUS_UNKNOWN,
    STATUS_UNSAT,
    stable_seed,
)

__all__ = ["ConstraintEngine", "Z3Engine"]

_IDENTIFIER = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\b")
_Z3_FUNCTIONS = frozenset(
    {
        "And",
        "Or",
        "Not",
        "Implies",
        "If",
        "Sum",
        "Abs",
        "Distinct",
        "Xor",
        "Int",
        "Real",
        "Bool",
        "BitVec",
        "BitVecVal",
        "Solver",
        "sat",
        "unsat",
        "unknown",
        "True",
        "False",
        "None",
        "len",
        "min",
        "max",
    }
)


class ConstraintEngine(ComputeEngine):
    name = "z3"
    family = "constraint"
    version = "1.0.0"
    required_packages = ("z3-solver",)
    capabilities = (
        "constraint",
        "constraints",
        "smt",
        "smtlib",
        "satisfiable",
        "satisfiability",
        "sat",
        "unsat",
        "solver",
        "logic",
        "inequality",
        "inequalities",
        "bounds",
        "feasible",
        "feasibility",
    )
    description = "SMT constraint solving and satisfiability checks (Z3)."

    def is_available(self) -> bool:
        try:
            import z3  # type: ignore[import-not-found]  # noqa: F401
            return True
        except Exception:
            return False

    def availability_reason(self) -> str:
        if self.is_available():
            return "available"
        return "missing_package:z3-solver"

    @staticmethod
    def _find_names(texts: Sequence[str], exclude: Sequence[str] = ()) -> List[str]:
        names: List[str] = []
        excluded = set(exclude) | set(_Z3_FUNCTIONS) | {"and", "or", "not", "True", "False", "None"}
        for text in texts:
            for match in _IDENTIFIER.findall(str(text)):
                if match in excluded or match in names:
                    continue
                names.append(match)
        return names

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        spec = dict(spec or {})
        seed = stable_seed(spec)
        if not self.is_available():
            result = self.unavailable_result(spec, reason="missing_package:z3-solver")
            result["seed"] = seed
            return result
        started = time.monotonic()
        try:
            import z3  # type: ignore[import-not-found]

            solver = z3.Solver()
            timeout_ms = max(1, int(float(timeout_s) * 1000))
            try:
                solver.set("timeout", timeout_ms)
            except Exception:
                pass

            variables: Dict[str, Any] = {}
            raw_vars = spec.get("variables") or spec.get("declarations") or []
            if isinstance(raw_vars, Mapping):
                for name, kind in raw_vars.items():
                    variables[str(name)] = self._declare(z3, str(name), kind if isinstance(kind, str) else None)
            else:
                for item in raw_vars or []:
                    if isinstance(item, Mapping):
                        name = str(item.get("name"))
                        variables[name] = self._declare(z3, name, item.get("type"))
                        domain = item.get("domain", item.get("bounds"))
                        if isinstance(domain, (list, tuple)) and len(domain) == 2:
                            solver.add(variables[name] >= self._coerce(z3, domain[0]))
                            solver.add(variables[name] <= self._coerce(z3, domain[1]))
                    else:
                        name = str(item)
                        variables[name] = z3.Int(name)

            raw_constraints: List[Any] = []
            smtlib = spec.get("smtlib") or spec.get("smt2")
            if isinstance(smtlib, str) and smtlib.strip():
                try:
                    assertions = z3.parse_smt2_string(smtlib)
                    for assertion in assertions:
                        solver.add(assertion)
                    raw_constraints.extend(assertions)
                except Exception as exc:  # noqa: BLE001
                    return self.make_result(
                        ok=False,
                        status=STATUS_FAIL,
                        inputs=spec,
                        seed=seed,
                        duration_seconds=self._timed(started, timeout_s),
                        error=f"{type(exc).__name__}: {exc}",
                        reason="smtlib_parse_error",
                    )

            for key in ("constraints", "equations", "assertions"):
                if spec.get(key) is not None:
                    value = spec[key]
                    if isinstance(value, (str, Mapping)):
                        raw_constraints.append(value)
                    else:
                        raw_constraints.extend(list(value))

            text_constraints: List[str] = []
            for item in raw_constraints:
                if isinstance(item, Mapping):
                    item = item.get("expr", item.get("expression", item.get("equation", item)))
                if isinstance(item, str):
                    text_constraints.append(item)

            if not variables and text_constraints:
                for name in self._find_names(text_constraints):
                    if name not in variables:
                        variables[name] = z3.Int(name)

            z3_env: Dict[str, Any] = {
                "And": z3.And,
                "Or": z3.Or,
                "Not": z3.Not,
                "Implies": z3.Implies,
                "If": z3.If,
                "Sum": z3.Sum,
                "Abs": z3.Abs if hasattr(z3, "Abs") else lambda x: x,
                "Distinct": z3.Distinct,
                "Xor": z3.Xor,
                "Int": z3.Int,
                "Real": z3.Real,
                "Bool": z3.Bool,
                "BitVec": z3.BitVec,
                "BitVecVal": z3.BitVecVal,
                "True": True,
                "False": False,
                "None": None,
            }
            z3_env.update(variables)

            for item in raw_constraints:
                if isinstance(item, Mapping):
                    item = item.get("expr", item.get("expression", item.get("equation", item)))
                if isinstance(item, str):
                    text = item.strip()
                    if "==" not in text and "=" in text and ">=" not in text and "<=" not in text and "!=" not in text:
                        text = text.replace("=", "==", 1)
                    try:
                        expr = eval(text, {"__builtins__": {}}, z3_env)  # noqa: S307 - restricted env
                    except Exception as exc:  # noqa: BLE001
                        return self.make_result(
                            ok=False,
                            status=STATUS_FAIL,
                            inputs=spec,
                            seed=seed,
                            duration_seconds=self._timed(started, timeout_s),
                            error=f"{type(exc).__name__}: {exc}",
                            reason="constraint_parse_error",
                        )
                    if isinstance(expr, bool):
                        expr = z3.BoolVal(expr)
                    solver.add(expr)
                else:
                    solver.add(item)

            # Optional prove mode: check whether goal follows from constraints.
            prove_mode = bool(spec.get("prove") or spec.get("prove_goal"))
            goal = spec.get("goal")
            if prove_mode and isinstance(goal, (str, list, tuple)):
                goals = [goal] if isinstance(goal, str) else list(goal)
                for raw_goal in goals:
                    text = str(raw_goal).strip()
                    if "==" not in text and "=" in text and ">=" not in text and "<=" not in text and "!=" not in text:
                        text = text.replace("=", "==", 1)
                    try:
                        expr = eval(text, {"__builtins__": {}}, z3_env)  # noqa: S307
                    except Exception as exc:  # noqa: BLE001
                        return self.make_result(
                            ok=False,
                            status=STATUS_FAIL,
                            inputs=spec,
                            seed=seed,
                            reason="goal_parse_error",
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    solver.add(z3.Not(expr))

            check = solver.check()
            duration = self._timed(started, timeout_s)
            if duration > float(timeout_s):
                return self.make_result(
                    ok=False,
                    status=STATUS_TIMEOUT,
                    inputs=spec,
                    seed=seed,
                    duration_seconds=duration,
                    reason="timeout",
                    verdict=STATUS_TIMEOUT,
                    satisfiable=None,
                    outputs={"verdict": STATUS_TIMEOUT},
                )
            if check == z3.sat:
                model = solver.model()
                model_values: Dict[str, Any] = {}
                for name, var in variables.items():
                    try:
                        val = model.eval(var, model_completion=True)
                        model_values[name] = self._python_value(val)
                    except Exception:
                        model_values[name] = None
                outputs = {
                    "verdict": STATUS_SAT,
                    "satisfiable": True,
                    "model": model_values,
                    "solution": model_values,
                    "variables": list(variables),
                }
                if prove_mode:
                    outputs["proved"] = False
                    outputs["counterexample"] = model_values
                    return self.make_result(
                        ok=False,
                        status=STATUS_UNSAT,
                        verdict=STATUS_SAT,
                        satisfiable=True,
                        model=model_values,
                        value=model_values,
                        outputs=outputs,
                        inputs=spec,
                        seed=seed,
                        duration_seconds=duration,
                        reason="goal_counterexample_found",
                        trace=[{"step": "check", "result": STATUS_SAT}],
                    )
                return self.make_result(
                    ok=True,
                    status=STATUS_SAT,
                    verdict=STATUS_SAT,
                    satisfiable=True,
                    model=model_values,
                    value=model_values,
                    outputs=outputs,
                    inputs=spec,
                    seed=seed,
                    duration_seconds=duration,
                    trace=[{"step": "check", "result": STATUS_SAT}],
                )
            if check == z3.unsat:
                outputs = {
                    "verdict": STATUS_UNSAT,
                    "satisfiable": False,
                    "proved": prove_mode,
                }
                return self.make_result(
                    ok=prove_mode,
                    status=STATUS_UNSAT,
                    verdict=STATUS_UNSAT,
                    satisfiable=False,
                    outputs=outputs,
                    inputs=spec,
                    seed=seed,
                    duration_seconds=duration,
                    reason="unsat",
                    trace=[{"step": "check", "result": STATUS_UNSAT}],
                )
            reason = ""
            try:
                reason = solver.reason_unknown()
            except Exception:
                reason = ""
            status = STATUS_TIMEOUT if "timeout" in str(reason).lower() or "canceled" in str(reason).lower() else STATUS_UNKNOWN
            return self.make_result(
                ok=False,
                status=status,
                verdict=status,
                satisfiable=None,
                outputs={"verdict": status, "reason_unknown": str(reason)},
                inputs=spec,
                seed=seed,
                duration_seconds=duration,
                reason=status,
                trace=[{"step": "check", "result": status}],
            )
        except Exception as exc:  # noqa: BLE001
            return self.make_result(
                ok=False,
                status=STATUS_TIMEOUT if isinstance(exc, TimeoutError) else STATUS_FAIL,
                inputs=spec,
                seed=seed,
                duration_seconds=self._timed(started, timeout_s),
                error=f"{type(exc).__name__}: {exc}",
                reason="constraint_error",
            )

    @staticmethod
    def _declare(z3: Any, name: str, kind: Any) -> Any:
        text = str(kind or "Int").strip()
        lowered = text.lower()
        if lowered in ("int", "integer", "int64"):
            return z3.Int(name)
        if lowered in ("real", "float", "double"):
            return z3.Real(name)
        if lowered in ("bool", "boolean"):
            return z3.Bool(name)
        match = re.match(r"bitvec\s*\(\s*(\d+)\s*\)", lowered)
        if match:
            return z3.BitVec(name, int(match.group(1)))
        return z3.Int(name)

    @staticmethod
    def _coerce(z3: Any, value: Any) -> Any:
        if isinstance(value, (int, float, bool)):
            return z3.RealVal(value) if isinstance(value, float) else z3.IntVal(int(value))
        text = str(value).strip()
        try:
            if "." in text:
                return z3.RealVal(text)
            return z3.IntVal(int(text))
        except Exception:
            return z3.IntVal(0)

    @staticmethod
    def _python_value(val: Any) -> Any:
        try:
            if val is None:
                return None
            if hasattr(val, "as_long"):
                return int(val.as_long())
            if hasattr(val, "numerator_as_long") and hasattr(val, "denominator_as_long"):
                num = val.numerator_as_long()
                den = val.denominator_as_long()
                if den and den != 1:
                    return num / den
                return num
            if hasattr(val, "is_bool"):
                return bool(val)
            if hasattr(val, "as_fraction"):
                frac = val.as_fraction()
                return frac.numerator if frac.denominator == 1 else float(frac)
            return str(val)
        except Exception:
            return str(val)


Z3Engine = ConstraintEngine
