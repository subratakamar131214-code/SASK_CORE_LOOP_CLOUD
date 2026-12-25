"""Numeric compute adapter (NumPy / SciPy) with graceful degradation."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Mapping, Optional

from .base import (
    ComputeEngine,
    ComputeResult,
    STATUS_FAIL,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    canonical_digest,
    safe_math_eval,
    stable_seed,
)

__all__ = ["NumericEngine", "NumPyEngine"]


class NumericEngine(ComputeEngine):
    name = "numeric"
    family = "numeric"
    version = "1.0.0"
    required_packages = ("numpy", "scipy")
    capabilities = (
        "numeric",
        "numbers",
        "array",
        "matrix",
        "vector",
        "mean",
        "average",
        "sum",
        "std",
        "variance",
        "dot",
        "matmul",
        "linear",
        "algebra",
        "statistics",
        "integrate",
        "quadrature",
        "data",
        "calculate",
    )
    description = "Deterministic numeric calculations and linear algebra (NumPy/SciPy)."

    def _numpy(self) -> Any:
        try:
            import numpy as np  # type: ignore[import-not-found]
            return np
        except Exception:
            return None

    def _scipy(self) -> Any:
        try:
            import scipy  # type: ignore[import-not-found]
            return scipy
        except Exception:
            return None

    def is_available(self) -> bool:
        return self._numpy() is not None or self._scipy() is not None

    def availability_reason(self) -> str:
        if self.is_available():
            return "available"
        return "missing_package:numpy"

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        spec = dict(spec or {})
        seed = stable_seed(spec)
        np = self._numpy()
        if np is None:
            result = self.unavailable_result(spec, reason="missing_package:numpy")
            result["seed"] = seed
            return result
        started = time.monotonic()
        try:
            try:
                np.random.seed(seed % (2**32 - 1))
            except Exception:
                pass
            op = str(spec.get("operation") or spec.get("op") or "").strip().lower()
            outputs: Dict[str, Any] = {"operation": op or "summary"}
            value: Any = None

            values = spec.get("values", spec.get("data"))
            if values is None and "array" in spec:
                values = spec["array"]

            if op in ("integrate", "integral", "quadrature") or (
                not op and spec.get("expression") and ("lower" in spec or "bounds" in spec)
            ):
                expr = spec.get("expression", spec.get("expr"))
                if expr is None:
                    raise ValueError("integrate requires 'expression'")
                var = str(spec.get("variable") or spec.get("var") or "x")
                bounds = spec.get("bounds") or [spec.get("lower", 0.0), spec.get("upper", 1.0)]
                lower, upper = float(bounds[0]), float(bounds[1])

                def _fn(x: float) -> float:
                    return float(safe_math_eval(str(expr), {var: x}))

                scipy = self._scipy()
                if scipy is not None:
                    try:
                        from scipy.integrate import quad  # type: ignore[import-not-found]
                        integral, error = quad(_fn, lower, upper)
                        outputs["integral"] = float(integral)
                        outputs["estimated_error"] = float(error)
                    except Exception:
                        scipy = None
                if scipy is None:
                    # Deterministic composite Simpson fallback.
                    n = 2000
                    h = (upper - lower) / n
                    total = _fn(lower) + _fn(upper)
                    for i in range(1, n):
                        total += (4 if i % 2 else 2) * _fn(lower + i * h)
                    outputs["integral"] = total * h / 3.0
                    outputs["method"] = "composite_simpson"
                outputs["bounds"] = [lower, upper]
                outputs["result"] = outputs["integral"]
                value = outputs["result"]
            elif op in ("dot", "dot_product"):
                a = spec.get("a", spec.get("vector_a"))
                b = spec.get("b", spec.get("vector_b"))
                if a is None or b is None:
                    pair = spec.get("vectors") or []
                    if len(pair) == 2:
                        a, b = pair
                value = np.dot(np.asarray(a, dtype=float), np.asarray(b, dtype=float))
                value = float(value)
                outputs["result"] = value
            elif op in ("matmul", "matrix_multiply", "multiply"):
                a = spec.get("a", spec.get("matrix_a"))
                b = spec.get("b", spec.get("matrix_b"))
                value = np.matmul(np.asarray(a, dtype=float), np.asarray(b, dtype=float))
                outputs["result"] = value.tolist()
                value = outputs["result"]
            elif op in ("solve_linear", "linear_solve", "linsolve"):
                a = spec.get("a", spec.get("matrix"))
                b = spec.get("b", spec.get("rhs"))
                arr_a = np.asarray(a, dtype=float)
                arr_b = np.asarray(b, dtype=float)
                sol = np.linalg.solve(arr_a, arr_b)
                outputs["result"] = sol.tolist()
                value = outputs["result"]
            elif op in ("det", "determinant"):
                a = spec.get("a", spec.get("matrix"))
                value = float(np.linalg.det(np.asarray(a, dtype=float)))
                outputs["result"] = value
            elif op in ("inverse", "inv"):
                a = spec.get("a", spec.get("matrix"))
                value = np.linalg.inv(np.asarray(a, dtype=float)).tolist()
                outputs["result"] = value
            elif op in ("eigenvalues", "eig"):
                a = spec.get("a", spec.get("matrix"))
                vals = np.linalg.eigvals(np.asarray(a, dtype=float))
                outputs["result"] = [float(v.real) if abs(v.imag) < 1e-12 else str(v) for v in vals]
                value = outputs["result"]
            elif op in ("rank",):
                a = spec.get("a", spec.get("matrix"))
                value = int(np.linalg.matrix_rank(np.asarray(a, dtype=float)))
                outputs["result"] = value
            elif values is not None:
                arr = np.asarray(values, dtype=float)
                outputs["count"] = int(arr.size)
                if op in ("mean", "average", "avg"):
                    value = float(np.mean(arr))
                elif op in ("sum", "total"):
                    value = float(np.sum(arr))
                elif op in ("std", "stdev", "standard_deviation"):
                    value = float(np.std(arr))
                elif op in ("var", "variance"):
                    value = float(np.var(arr))
                elif op in ("min", "minimum"):
                    value = float(np.min(arr))
                elif op in ("max", "maximum"):
                    value = float(np.max(arr))
                elif op in ("median",):
                    value = float(np.median(arr))
                elif op in ("norm", "l2_norm"):
                    value = float(np.linalg.norm(arr))
                else:
                    outputs.update(
                        {
                            "mean": float(np.mean(arr)),
                            "sum": float(np.sum(arr)),
                            "std": float(np.std(arr)),
                            "variance": float(np.var(arr)),
                            "min": float(np.min(arr)),
                            "max": float(np.max(arr)),
                            "median": float(np.median(arr)),
                        }
                    )
                    value = outputs["mean"]
                outputs["result"] = value
            elif spec.get("expression", spec.get("expr")) is not None:
                raw_vars = spec.get("variables") or spec.get("values") or spec.get("inputs") or {}
                variables = dict(raw_vars) if isinstance(raw_vars, Mapping) else {}
                # Replace symbolic values that are numeric strings.
                for key, val in list(variables.items()):
                    if isinstance(val, str):
                        try:
                            variables[key] = float(val)
                        except ValueError:
                            pass
                value = safe_math_eval(str(spec.get("expression", spec.get("expr"))), variables)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                    value = float(value)
                outputs["result"] = value
            else:
                raise ValueError("numeric spec requires values, matrix, or expression")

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
            outputs["result_digest"] = canonical_digest(outputs.get("result"))
            return self.make_result(
                ok=True,
                status=STATUS_SUCCESS,
                value=value,
                outputs=outputs,
                inputs=spec,
                seed=seed,
                duration_seconds=duration,
                trace=[{"step": op or "summary", "result": outputs.get("result")}],
            )
        except Exception as exc:  # noqa: BLE001
            duration = self._timed(started, timeout_s)
            return self.make_result(
                ok=False,
                status=STATUS_TIMEOUT if isinstance(exc, TimeoutError) else STATUS_FAIL,
                inputs=spec,
                seed=seed,
                duration_seconds=duration,
                error=f"{type(exc).__name__}: {exc}",
                reason="numeric_error",
            )


NumPyEngine = NumericEngine
