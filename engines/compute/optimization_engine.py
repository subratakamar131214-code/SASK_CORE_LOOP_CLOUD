"""Optimization compute adapter (SciPy / OR-Tools) with graceful degradation."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence

from .base import (
    ComputeEngine,
    ComputeResult,
    STATUS_FAIL,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    STATUS_UNSAT,
    safe_math_eval,
    stable_seed,
)

__all__ = ["OptimizationEngine"]


class OptimizationEngine(ComputeEngine):
    name = "optimization"
    family = "optimization"
    version = "1.0.0"
    required_packages = ("scipy", "ortools")
    capabilities = (
        "optimization",
        "optimize",
        "optimise",
        "minimize",
        "minimise",
        "maximize",
        "maximise",
        "objective",
        "linear_program",
        "linear programming",
        "lp",
        "scheduling",
        "allocation",
        "cost",
        "minimum",
        "maximum",
    )
    description = "Deterministic constrained optimization (SciPy linprog / OR-Tools)."

    def _scipy(self) -> Any:
        try:
            from scipy import optimize  # type: ignore[import-not-found]
            return optimize
        except Exception:
            return None

    def _ortools(self) -> Any:
        try:
            from ortools.linear_solver import pywraplp  # type: ignore[import-not-found]
            return pywraplp
        except Exception:
            return None

    def is_available(self) -> bool:
        return self._scipy() is not None or self._ortools() is not None

    def availability_reason(self) -> str:
        if self.is_available():
            return "available"
        return "missing_package:scipy_or_ortools"

    def _vector_from_objective(self, objective: Any, names: Optional[Sequence[str]] = None) -> tuple[List[float], List[str]]:
        if isinstance(objective, Mapping):
            keys = list(names) if names else list(objective.keys())
            return [float(objective.get(k, 0.0)) for k in keys], [str(k) for k in keys]
        if isinstance(objective, (list, tuple)):
            values = [float(v) for v in objective]
            return values, [str(n) for n in (names or [f"x{i}" for i in range(len(values))])]
        if isinstance(objective, str):
            # Parse a linear expression like "2*x + 3*y".
            terms = [t.strip() for t in objective.replace("-", "+-").split("+") if t.strip()]
            coefficients: Dict[str, float] = {}
            order: List[str] = []
            for term in terms:
                if "*" in term:
                    coeff_text, _, name = term.partition("*")
                    coeff = float(coeff_text) if coeff_text not in ("", "+") else 1.0
                    name = name.strip()
                else:
                    try:
                        coeff = float(term)
                        name = "__constant__"
                    except ValueError:
                        coeff = 1.0 if not term.startswith("-") else -1.0
                        name = term.lstrip("+-").strip()
                if name not in coefficients:
                    order.append(name)
                    coefficients[name] = 0.0
                coefficients[name] += coeff
            names_out = [n for n in order if n != "__constant__"]
            return [coefficients[n] for n in names_out], names_out
        raise ValueError("unsupported objective format")

    def execute(self, spec: dict, timeout_s: float = 15.0) -> ComputeResult:
        spec = dict(spec or {})
        seed = stable_seed(spec)
        scipy_opt = self._scipy()
        ortools = self._ortools()
        if scipy_opt is None and ortools is None:
            result = self.unavailable_result(spec, reason="missing_package:scipy_or_ortools")
            result["seed"] = seed
            return result
        started = time.monotonic()
        try:
            op = str(spec.get("operation") or spec.get("op") or "linear_program").strip().lower()
            sense = str(spec.get("sense") or spec.get("direction") or "min").strip().lower()
            maximize = sense.startswith("max")
            objective_raw = spec.get("objective", spec.get("cost", spec.get("c")))
            if objective_raw is None:
                raise ValueError("optimization requires 'objective'")
            var_names = spec.get("variables") or spec.get("var_names")
            if isinstance(var_names, Mapping):
                var_names = list(var_names.keys())
            elif var_names is not None:
                var_names = [str(v) for v in var_names]
            c, names = self._vector_from_objective(objective_raw, var_names)
            n = len(c)
            if n == 0:
                raise ValueError("empty objective")

            bounds_raw = spec.get("bounds")
            bounds: List[Any] = []
            if isinstance(bounds_raw, Mapping):
                for name in names:
                    bounds.append(tuple(bounds_raw.get(name, (0, None))))
            elif isinstance(bounds_raw, (list, tuple)) and bounds_raw:
                for item in bounds_raw:
                    if isinstance(item, (list, tuple)) and len(item) == 2:
                        bounds.append((item[0], item[1]))
                    else:
                        bounds.append((0, None))
            else:
                bounds = [(0, None) for _ in range(n)]

            a_ub = spec.get("A_ub", spec.get("A_ineq"))
            b_ub = spec.get("b_ub", spec.get("b_ineq"))
            a_eq = spec.get("A_eq")
            b_eq = spec.get("b_eq")
            backends = []
            if scipy_opt is not None:
                backends.append("scipy")
            if ortools is not None:
                backends.append("ortools")
            requested_backend = str(spec.get("backend") or spec.get("solver") or "").strip().lower()
            if requested_backend in ("scipy", "scipy_optimize"):
                backends = ["scipy"] if scipy_opt is not None else []
            elif requested_backend in ("ortools", "or-tools"):
                backends = ["ortools"] if ortools is not None else []

            errors: List[str] = []
            for backend in backends:
                if backend == "scipy" and scipy_opt is not None:
                    c_vec = [-v for v in c] if maximize else list(c)
                    kwargs: Dict[str, Any] = {"c": c_vec, "bounds": bounds, "method": "highs"}
                    if a_ub is not None and b_ub is not None:
                        kwargs["A_ub"] = a_ub
                        kwargs["b_ub"] = b_ub
                    if a_eq is not None and b_eq is not None:
                        kwargs["A_eq"] = a_eq
                        kwargs["b_eq"] = b_eq
                    try:
                        res = scipy_opt.linprog(**kwargs)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"scipy:{type(exc).__name__}: {exc}")
                        continue
                    duration = self._timed(started, timeout_s)
                    outputs = {
                        "backend": "scipy",
                        "sense": "max" if maximize else "min",
                        "variables": names,
                        "status_code": int(getattr(res, "status", -1)),
                        "message": str(getattr(res, "message", "")),
                    }
                    if bool(getattr(res, "success", False)):
                        fun = float(res.fun)
                        if maximize:
                            fun = -fun
                        solution = list(getattr(res, "x", []) or [])
                        model = {name: float(solution[i]) for i, name in enumerate(names) if i < len(solution)}
                        outputs.update({"objective": fun, "solution": model})
                        if duration > float(timeout_s):
                            return self.make_result(
                                ok=False, status=STATUS_TIMEOUT, inputs=spec, outputs=outputs,
                                seed=seed, duration_seconds=duration, reason="timeout",
                            )
                        return self.make_result(
                            ok=True,
                            status=STATUS_SUCCESS,
                            value=fun,
                            outputs=outputs,
                            inputs=spec,
                            seed=seed,
                            duration_seconds=duration,
                            trace=[{"step": "linprog", "backend": "scipy", "objective": fun}],
                        )
                    status_code = int(getattr(res, "status", -1))
                    if status_code == 2:
                        # Infeasible linear program -> constraint fence.
                        outputs["verdict"] = STATUS_UNSAT
                        return self.make_result(
                            ok=False,
                            status=STATUS_UNSAT,
                            inputs=spec,
                            outputs=outputs,
                            seed=seed,
                            duration_seconds=duration,
                            reason="infeasible",
                            verdict=STATUS_UNSAT,
                        )
                    if status_code == 1:
                        return self.make_result(
                            ok=False,
                            status=STATUS_TIMEOUT if "time" in str(getattr(res, "message", "")).lower() else STATUS_FAIL,
                            inputs=spec,
                            outputs=outputs,
                            seed=seed,
                            duration_seconds=duration,
                            reason="iteration_or_time_limit",
                        )
                    return self.make_result(
                        ok=False,
                        status=STATUS_FAIL,
                        inputs=spec,
                        outputs=outputs,
                        seed=seed,
                        duration_seconds=duration,
                        reason="solver_failed",
                        error=str(getattr(res, "message", "")),
                    )
                if backend == "ortools" and ortools is not None:
                    try:
                        solver = ortools.Solver.CreateSolver("GLOP") or ortools.Solver.CreateSolver("CBC")
                        if solver is None:
                            errors.append("ortools:no_solver_backend")
                            continue
                        solver.SetTimeLimit(max(1, int(float(timeout_s) * 1000)))
                        x_vars = []
                        for i, name in enumerate(names):
                            lo, hi = bounds[i] if i < len(bounds) else (0, None)
                            lo_v = -solver.infinity() if lo is None else float(lo)
                            hi_v = solver.infinity() if hi is None else float(hi)
                            x_vars.append(solver.NumVar(lo_v, hi_v, str(name)))
                        rows_ub = list(zip(a_ub or [], b_ub or []))
                        for coeffs, rhs in rows_ub:
                            solver.Add(sum(float(coeffs[i]) * x_vars[i] for i in range(min(n, len(coeffs)))) <= float(rhs))
                        rows_eq = list(zip(a_eq or [], b_eq or []))
                        for coeffs, rhs in rows_eq:
                            solver.Add(sum(float(coeffs[i]) * x_vars[i] for i in range(min(n, len(coeffs)))) == float(rhs))
                        objective = solver.Objective()
                        for i in range(n):
                            objective.SetCoefficient(x_vars[i], float(c[i]))
                        if maximize:
                            objective.SetMaximization()
                        else:
                            objective.SetMinimization()
                        status_code = solver.Solve()
                        duration = self._timed(started, timeout_s)
                        outputs = {"backend": "ortools", "sense": "max" if maximize else "min", "variables": names, "status_code": int(status_code)}
                        if status_code == ortools.Solver.OPTIMAL:
                            fun = float(objective.Value())
                            model = {name: float(x_vars[i].solution_value()) for i, name in enumerate(names)}
                            outputs.update({"objective": fun, "solution": model})
                            return self.make_result(
                                ok=True, status=STATUS_SUCCESS, value=fun, outputs=outputs,
                                inputs=spec, seed=seed, duration_seconds=duration,
                                trace=[{"step": "ortools", "objective": fun}],
                            )
                        if status_code == ortools.Solver.INFEASIBLE:
                            outputs["verdict"] = STATUS_UNSAT
                            return self.make_result(
                                ok=False, status=STATUS_UNSAT, inputs=spec, outputs=outputs,
                                seed=seed, duration_seconds=duration, reason="infeasible",
                                verdict=STATUS_UNSAT,
                            )
                        if status_code in (ortools.Solver.FEASIBLE, ortools.Solver.NOT_SOLVED):
                            status = STATUS_TIMEOUT if status_code == ortools.Solver.NOT_SOLVED else STATUS_FAIL
                            return self.make_result(
                                ok=False, status=status, inputs=spec, outputs=outputs,
                                seed=seed, duration_seconds=duration, reason="not_optimal",
                            )
                        return self.make_result(
                            ok=False, status=STATUS_FAIL, inputs=spec, outputs=outputs,
                            seed=seed, duration_seconds=duration, reason="solver_failed",
                        )
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"ortools:{type(exc).__name__}: {exc}")
                        continue

            return self.make_result(
                ok=False,
                status=STATUS_FAIL,
                inputs=spec,
                seed=seed,
                duration_seconds=self._timed(started, timeout_s),
                reason="no_optimization_backend",
                error="; ".join(errors) if errors else "no_backend_available",
            )
        except Exception as exc:  # noqa: BLE001
            return self.make_result(
                ok=False,
                status=STATUS_TIMEOUT if isinstance(exc, TimeoutError) else STATUS_FAIL,
                inputs=spec,
                seed=seed,
                duration_seconds=self._timed(started, timeout_s),
                error=f"{type(exc).__name__}: {exc}",
                reason="optimization_error",
            )
