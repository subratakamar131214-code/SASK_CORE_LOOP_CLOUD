"""Explicit ceiling accounting for SASK v2.0-autonomy.

Every task result can hit a concrete ceiling. This module classifies that
ceiling instead of silently claiming completion:

    compute_budget              bounded time/compute budget exhausted
    memory_cap                  bounded memory budget exhausted
    missing_backend             solver/backend/toolchain unavailable
    boundary_status             undecidable or out-of-fragment boundary
    physical_validation_required result is model-level only

No function here fabricates completion and none escalates to a human. Hard
external/auth/policy blockers stay explicit in the record that produced them.
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

CEILING_REASONS = (
    "compute_budget",
    "memory_cap",
    "missing_backend",
    "boundary_status",
    "physical_validation_required",
)

PHYSICAL_BACKENDS = frozenset({"pint"})


def classify_ceiling(
    result: Mapping[str, Any],
    *,
    backend_available: bool = True,
    physical_domain: bool = False,
    backend: Optional[str] = None,
) -> Optional[str]:
    """Return one ``ceiling_reason`` when a task hits a ceiling, else ``None``."""
    existing = result.get("ceiling_reason")
    if existing in CEILING_REASONS:
        return str(existing)
    outcome = str(result.get("outcome") or "")
    if result.get("unavailable") or not backend_available:
        return "missing_backend"
    if outcome == "timeout" or result.get("timed_out") or result.get("budget_exhausted"):
        return "compute_budget"
    if result.get("memory_exceeded") or result.get("memory_cap") or result.get("out_of_memory"):
        return "memory_cap"
    if bool(result.get("physical_validation_required")) or physical_domain:
        return "physical_validation_required"
    if backend in PHYSICAL_BACKENDS:
        return "physical_validation_required"
    if outcome in ("unknown_undecidable", "out_of_fragment"):
        return "boundary_status"
    return None


def apply_ceiling(
    result: Dict[str, Any],
    *,
    backend_available: bool = True,
    physical_domain: bool = False,
    backend: Optional[str] = None,
) -> Dict[str, Any]:
    """Attach ``ceiling_reason`` and preserve ``physical_validation_required``."""
    if physical_domain or backend in PHYSICAL_BACKENDS or bool(
        result.get("physical_validation_required")
    ):
        result["physical_validation_required"] = True
    reason = classify_ceiling(
        result,
        backend_available=backend_available,
        physical_domain=physical_domain,
        backend=backend,
    )
    if reason is not None:
        result["ceiling_reason"] = reason
    else:
        result.setdefault("ceiling_reason", None)
    return result


def ceiling_counts(results: Any) -> Dict[str, int]:
    """Count ceiling reasons across an iterable of result mappings."""
    counts: Dict[str, int] = {}
    for item in results or []:
        if not isinstance(item, Mapping):
            continue
        reason = item.get("ceiling_reason")
        if reason in CEILING_REASONS:
            key = str(reason)
            counts[key] = counts.get(key, 0) + 1
    return counts
