"""Constraint & Budget Guard.

Enforces units, memory/runtime ceilings, and schema invariants before a
candidate reaches ``verify.py``. It only clamps and rejects - it never raises
the constitutional ceilings.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Mapping, Optional, Tuple


class BudgetViolation(ValueError):
    """Raised when a candidate violates a hard schema or budget invariant."""


DEFAULT_BUDGETS: Dict[str, float] = {
    "compute_seconds": 30.0,
    "memory_mb": 512.0,
    "latency_ms": 250.0,
}

UNIT_KEYS = frozenset({"compute_seconds", "memory_mb", "latency_ms"})

REQUIRED_SCHEMA_KEYS = ("kind", "source")


class ConstraintBudgetGuard:
    """Validates candidate specs against schema, units, and ceilings."""

    def __init__(
        self,
        *,
        repo_root: Optional[Any] = None,
        ceilings: Optional[Mapping[str, float]] = None,
    ) -> None:
        self.repo_root = repo_root
        defaults = self._constitutional_ceilings()
        defaults.update(DEFAULT_BUDGETS)
        if ceilings:
            for key, value in ceilings.items():
                if key in defaults:
                    try:
                        number = float(value)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(number) and number > 0:
                        defaults[key] = min(defaults[key], number) if key in UNIT_KEYS else number
        self.ceilings = defaults

    @staticmethod
    def _constitutional_ceilings() -> Dict[str, float]:
        """Read hard ceilings from scale_orchestrator without raising."""
        try:
            from scale_orchestrator import ConstitutionalLimits  # local import

            limits = ConstitutionalLimits()
            max_cycles = float(getattr(limits, "max_cycle_seconds", 20400.0))
        except Exception:
            max_cycles = 20400.0
        # Conservative software-execution ceilings: never exceed constitutional limits.
        return {
            "compute_seconds": min(30.0, max_cycles),
            "memory_mb": 512.0,
            "latency_ms": 250.0,
        }

    def _check_budget(self, budgets: Mapping[str, Any]) -> Tuple[List[str], Dict[str, float]]:
        violations: List[str] = []
        clamped: Dict[str, float] = {}
        for key, value in budgets.items():
            if key not in UNIT_KEYS:
                violations.append(f"unknown_unit:{key}")
                continue
            if isinstance(value, bool):
                violations.append(f"invalid_budget:{key}")
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                violations.append(f"invalid_budget:{key}")
                continue
            if not math.isfinite(number) or number <= 0:
                violations.append(f"non_positive_budget:{key}")
                continue
            ceiling = self.ceilings.get(key, number)
            if number > ceiling:
                violations.append(f"budget_ceiling_exceeded:{key}")
                number = ceiling
            clamped[key] = number
        return violations, clamped

    def check_schema(self, candidate: Mapping[str, Any]) -> List[str]:
        violations: List[str] = []
        for key in REQUIRED_SCHEMA_KEYS:
            if not candidate.get(key):
                violations.append(f"missing_schema_key:{key}")
        if "prompt" in candidate and not isinstance(candidate.get("prompt"), str):
            violations.append("prompt_not_string")
        budgets = candidate.get("budgets")
        if budgets is not None and not isinstance(budgets, Mapping):
            violations.append("budgets_not_mapping")
        scores = candidate.get("value_score")
        if scores is not None and not isinstance(scores, (int, float)):
            violations.append("value_score_not_numeric")
        return violations

    def validate(self, candidate: Mapping[str, Any]) -> Dict[str, Any]:
        """Validate one candidate; never raises on bad data."""
        violations = self.check_schema(candidate)
        budgets = candidate.get("budgets")
        clamped: Dict[str, float] = {}
        if isinstance(budgets, Mapping):
            budget_violations, clamped = self._check_budget(budgets)
            violations.extend(budget_violations)
        return {
            "ok": not violations,
            "violations": violations,
            "clamped_budgets": clamped,
            "deterministic": True,
        }

    def clamp(self, candidate: Dict[str, Any]) -> Dict[str, Any]:
        """Return a copy with budgets clamped to ceilings (no rejection)."""
        copy = dict(candidate)
        budgets = copy.get("budgets")
        if isinstance(budgets, Mapping):
            _, clamped = self._check_budget(budgets)
            copy["budgets"] = clamped
        return copy

    def require(self, candidate: Mapping[str, Any]) -> Dict[str, Any]:
        """Validate and raise ``BudgetViolation`` on any invariant failure."""
        result = self.validate(candidate)
        if not result["ok"]:
            raise BudgetViolation("; ".join(result["violations"]))
        return result
