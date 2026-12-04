"""Software-only simulated worlds for SASK v2.0.

All output from this package is tagged ``[SIM-RULE]`` and explicitly disclaims
physical reality. See :mod:`sim_world.architect` for the deterministic engine.
"""

from .architect import (
    FORMAL_MATH,
    PROVENANCE_LABELS,
    REAL_PHYSICS,
    SIM_RULE,
    SimAssertion,
    SimContext,
    SimError,
    SimRule,
    SimRuleError,
    SimVariable,
    SimWorld,
    deterministic_probe,
)

__all__ = [
    "FORMAL_MATH",
    "PROVENANCE_LABELS",
    "REAL_PHYSICS",
    "SIM_RULE",
    "SimAssertion",
    "SimContext",
    "SimError",
    "SimRule",
    "SimRuleError",
    "SimVariable",
    "SimWorld",
    "deterministic_probe",
]
