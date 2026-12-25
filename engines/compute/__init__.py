"""Constructive compute layer: mid-loop calculators, solvers, and routers."""

from .base import (
    ComputeEngine,
    ComputeResult,
    ComputeTimeout,
    FAMILIES,
    FENCED_STATUSES,
    STATUS_FAIL,
    STATUS_FALSIFIED,
    STATUS_PROVED,
    STATUS_SAT,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    STATUS_UNKNOWN,
    STATUS_UNSAT,
    canonical_digest,
    deterministic_env,
    safe_math_eval,
    sanitize_env,
    stable_seed,
    strip_secrets_from_env,
)
from .symbolic_engine import SymbolicEngine, SymPyEngine
from .numeric_engine import NumericEngine, NumPyEngine
from .constraint_engine import ConstraintEngine, Z3Engine
from .optimization_engine import OptimizationEngine
from .formal_model_engine import FormalModelEngine
from .registry import (
    CatalogList,
    ComputeRegistry,
    EngineCollection,
    compute_registry,
    default_engines,
)

__all__ = [
    "CatalogList",
    "ComputeEngine",
    "ComputeRegistry",
    "ComputeResult",
    "ComputeTimeout",
    "ConstraintEngine",
    "EngineCollection",
    "FAMILIES",
    "FENCED_STATUSES",
    "FormalModelEngine",
    "NumericEngine",
    "NumPyEngine",
    "OptimizationEngine",
    "STATUS_FAIL",
    "STATUS_FALSIFIED",
    "STATUS_PROVED",
    "STATUS_SAT",
    "STATUS_SKIPPED",
    "STATUS_SUCCESS",
    "STATUS_TIMEOUT",
    "STATUS_UNKNOWN",
    "STATUS_UNSAT",
    "SymbolicEngine",
    "SymPyEngine",
    "Z3Engine",
    "canonical_digest",
    "compute_registry",
    "default_engines",
    "deterministic_env",
    "safe_math_eval",
    "sanitize_env",
    "stable_seed",
    "strip_secrets_from_env",
]
