"""Symbolic compute adapter (SymPy) with graceful degradation."""

from __future__ import annotations

import time
from typing import Any, Dict, List, Mapping, Optional

from .base import (
    ComputeEngine,
    ComputeResult,
    STATUS_FAIL,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    safe_math_eval,
    stable_seed,
)

__all__ = ["SymbolicEngine", "SymPyEngine"]


class SymbolicEngine(ComputeEngine):
    name = "sympy"
    family = "symbolic"
    version = "1.0.0"
    required_packages = ("sympy",)
    capabilities = (
        "symbolic",
        "algebra",
        "equation",
        "equations",
        "simplify",
        "solve",
        "derivative",
        "differentiate",
        "integral",
        "integrate",
        "factor",
        "expand",
        "substitute",
        "expression",
        "math",
    )
    description = "Symbolic algebra, equation solving, differentiation and integration (SymPy)."

    def is_available(self) -> bool:
        try:
            import sympy  # type: ignore[import-not-found]  # noqa: F401
            return True
        except Exception:
            return False

    def availability_reason(self) -> str:
        if self.is_available():
            return "available"
        return "missing_package:sympy"

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        spec = dict(spec or {})
        seed = stable_seed(spec)
        if not self.is_available():
            result = self.unavailable_result(spec, reason="missing_package:sympy")
            result["seed"] = seed
            return result
        started = time.monotonic()
        try:
            import sympy
            op = str(spec.get("operation") or spec.get("op") or "").strip().lower()
            expr_text = spec.get("expression", spec.get("expr", spec.get("formula")))
            equations = spec.get("equations")
            if not op:
                if equations is not None and expr_text is None:
                    op = "solve"
                elif expr_text is not None:
                    op = "simplify"
                else:
                    op = "simplify"

            variables = spec.get("variables") or spec.get("symbols") or []
            symbol_map: Dict[str, Any] = {}
            if isinstance(variables, Mapping):
                for name in variables:
                    symbol_map[str(name)] = sympy.Symbol(str(name))
            else:
                for name in variables or []:
                    if isinstance(name, Mapping):
                        symbol_map[str(name.get("name"))] = sympy.Symbol(str(name.get("name")))
                    else:
                        symbol_map[str(name)] = sympy.Symbol(str(name))

            outputs: Dict[str, Any] = {"operation": op}

            def _parse(text: Any) -> Any:
                local = dict(symbol_map)
                # Auto-declare free symbols as symbols deterministically.
                try:
                    parsed = sympy.sympify(str(text), locals=local)
                except Exception:
                    parsed = sympy.sympify(str(text))
                return parsed

            if op in ("solve", "solve_linear", "roots"):
                raw_eqs: List[Any] = []
                if equations is not None:
                    if isinstance(equations, (str, Mapping)):
                        raw_eqs = [equations]
                    else:
                        raw_eqs = list(equations)
                elif expr_text is not None:
                    raw_eqs = [expr_text]
                parsed_eqs = []
                for raw in raw_eqs:
                    if isinstance(raw, Mapping):
                        raw = raw.get("equation", raw.get("expr", raw))
                    text = str(raw)
                    if "==" in text:
                        lhs, rhs = text.split("==", 1)
                        parsed_eqs.append(sympy.Eq(_parse(lhs), _parse(rhs)))
                    elif "=" in text:
                        lhs, rhs = text.split("=", 1)
                        parsed_eqs.append(sympy.Eq(_parse(lhs), _parse(rhs)))
                    else:
                        parsed_eqs.append(_parse(text))
                solve_symbols = list(symbol_map.values())
                if not solve_symbols:
                    free = set()
                    for eq in parsed_eqs:
                        free.update(getattr(eq, "free_symbols", set()))
                    solve_symbols = sorted(free, key=lambda s: str(s))
                solution = sympy.solve(parsed_eqs, solve_symbols, dict=True)
                outputs["solutions"] = [
                    {str(k): str(v) for k, v in (sol or {}).items()} for sol in (solution or [])
                ]
                outputs["result"] = outputs["solutions"]
                outputs["symbols"] = [str(s) for s in solve_symbols]
                outputs["count"] = len(outputs["solutions"])
                value = outputs["solutions"]
            elif op in ("derivative", "differentiate", "diff"):
                expr = _parse(expr_text if expr_text is not None else "0")
                var_name = spec.get("variable") or spec.get("var")
                if var_name is not None and str(var_name) in symbol_map:
                    var = symbol_map[str(var_name)]
                elif var_name is not None:
                    var = sympy.Symbol(str(var_name))
                else:
                    free = sorted(getattr(expr, "free_symbols", set()), key=lambda s: str(s))
                    var = free[0] if free else sympy.Symbol("x")
                order = int(spec.get("order") or 1)
                value = sympy.diff(expr, var, order)
                outputs["result"] = str(value)
                outputs["symbols"] = [str(var)]
            elif op in ("integrate", "integral", "antiderivative"):
                expr = _parse(expr_text if expr_text is not None else "0")
                var_name = spec.get("variable") or spec.get("var")
                if var_name is not None and str(var_name) in symbol_map:
                    var = symbol_map[str(var_name)]
                elif var_name is not None:
                    var = sympy.Symbol(str(var_name))
                else:
                    free = sorted(getattr(expr, "free_symbols", set()), key=lambda s: str(s))
                    var = free[0] if free else sympy.Symbol("x")
                limits = spec.get("limits")
                if limits is None and "lower" in spec and "upper" in spec:
                    limits = [spec.get("lower"), spec.get("upper")]
                if limits is not None:
                    value = sympy.integrate(expr, (var, _parse(limits[0]), _parse(limits[1])))
                else:
                    value = sympy.integrate(expr, var)
                outputs["result"] = str(value)
                outputs["symbols"] = [str(var)]
            elif op in ("substitute", "subs", "substitution"):
                expr = _parse(expr_text if expr_text is not None else "0")
                raw_subs = spec.get("substitutions") or spec.get("subs") or spec.get("values") or {}
                subs_map = {}
                if isinstance(raw_subs, Mapping):
                    for key, val in raw_subs.items():
                        sym = symbol_map.get(str(key)) or sympy.Symbol(str(key))
                        subs_map[sym] = _parse(val) if isinstance(val, str) else val
                else:
                    for pair in raw_subs:
                        sym = symbol_map.get(str(pair[0])) or sympy.Symbol(str(pair[0]))
                        subs_map[sym] = _parse(pair[1]) if isinstance(pair[1], str) else pair[1]
                value = expr.subs(subs_map)
                value = sympy.simplify(value)
                outputs["result"] = str(value)
            elif op in ("factor", "expand", "simplify", "evaluate", "eval", "evalf", "numeric"):
                expr = _parse(expr_text if expr_text is not None else "0")
                if op == "factor":
                    value = sympy.factor(expr)
                elif op == "expand":
                    value = sympy.expand(expr)
                elif op in ("evaluate", "eval", "evalf", "numeric"):
                    substituted = expr
                    raw_subs = spec.get("values") or spec.get("substitutions") or {}
                    if isinstance(raw_subs, Mapping) and raw_subs:
                        subs_map = {}
                        for key, val in raw_subs.items():
                            sym = symbol_map.get(str(key)) or sympy.Symbol(str(key))
                            subs_map[sym] = _parse(val) if isinstance(val, str) else val
                        substituted = expr.subs(subs_map)
                    value = sympy.N(substituted) if op != "numeric" else substituted.evalf()
                else:
                    value = sympy.simplify(expr)
                outputs["result"] = str(value)
                try:
                    numeric = complex(value)
                    if abs(numeric.imag) < 1e-12:
                        outputs["numeric_value"] = float(numeric.real)
                except Exception:
                    pass
            elif op in ("limit",):
                expr = _parse(expr_text if expr_text is not None else "0")
                var_name = spec.get("variable") or spec.get("var") or "x"
                var = symbol_map.get(str(var_name)) or sympy.Symbol(str(var_name))
                point = _parse(spec.get("point", 0))
                value = sympy.limit(expr, var, point)
                outputs["result"] = str(value)
            else:
                # Generic fallback: simplify the expression if present.
                if expr_text is None:
                    raise ValueError(f"unsupported symbolic operation: {op}")
                value = sympy.simplify(_parse(expr_text))
                outputs["result"] = str(value)

            duration = self._timed(started, timeout_s)
            if duration > float(timeout_s):
                return self.make_result(
                    ok=False,
                    status=STATUS_TIMEOUT,
                    inputs=spec,
                    outputs=outputs,
                    seed=seed,
                    duration_seconds=duration,
                    reason="timeout",
                )
            outputs["free_symbols"] = sorted(str(s) for s in getattr(value, "free_symbols", set())) if hasattr(value, "free_symbols") else []
            return self.make_result(
                ok=True,
                status=STATUS_SUCCESS,
                value=outputs.get("result"),
                outputs=outputs,
                inputs=spec,
                seed=seed,
                duration_seconds=duration,
                trace=[{"step": op, "result": outputs.get("result")}],
            )
        except Exception as exc:  # noqa: BLE001
            duration = self._timed(started, timeout_s)
            status = STATUS_TIMEOUT if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower() else STATUS_FAIL
            return self.make_result(
                ok=False,
                status=status,
                inputs=spec,
                seed=seed,
                duration_seconds=duration,
                error=f"{type(exc).__name__}: {exc}",
                reason="symbolic_error",
            )


SymPyEngine = SymbolicEngine
