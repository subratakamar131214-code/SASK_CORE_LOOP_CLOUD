"""Local-first deterministic micro-engine pack for SASK v2.0-autonomy.

Every engine is deterministic, stdlib-only, and makes no external API calls.
They support ``engineer.py``, ``wish_engine.py``, ``scale_orchestrator.py`` and
``mutate.py`` without changing existing schemas.
"""

from .constraint_budget_guard import ConstraintBudgetGuard, BudgetViolation
from .failure_distiller import FailureDistiller, wall_signature
from .oracle_guard import NoTestTamperingOracleGuard
from .replay_harness import ReplayRegressionHarness
from .router_triage import (
    LANE_FAST_CODEGEN,
    LANE_QUARANTINE,
    LANE_RESEARCH_VAULTS,
    LANE_SIM_WORLD,
    RouterTriageEngine,
)
from .skill_indexer import VerifiedSkillIndexer

__all__ = [
    "BudgetViolation",
    "ConstraintBudgetGuard",
    "FailureDistiller",
    "LANE_FAST_CODEGEN",
    "LANE_QUARANTINE",
    "LANE_RESEARCH_VAULTS",
    "LANE_SIM_WORLD",
    "NoTestTamperingOracleGuard",
    "ReplayRegressionHarness",
    "RouterTriageEngine",
    "VerifiedSkillIndexer",
    "wall_signature",
]
