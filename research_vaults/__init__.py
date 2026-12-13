"""Automatic three-tier research vault pipeline for SASK.

End-of-cycle outputs (findings, benchmarks, engineering notes) are scored on four
deterministic fields and filed into one of three tiers without manual sorting:

* ``research_vaults/tier_1_high``   — verified, high-readiness results.
* ``research_vaults/tier_2_medium`` — valid intermediate heuristics/prototypes.
* ``research_vaults/tier_3_low``    — preliminary / non-viable notes kept for
  deduplication history.

Records are deduplicated by SHA-256 content hash and every routing decision is
appended to ``research_vaults/vault_index.jsonl``. This package is local-only:
it never opens a socket, never reads a secret, and never writes outside
``research_vaults/``.
"""

from .vault_router import (
    INDEX_NAME,
    TIER_DIRS,
    TIER_HIGH,
    TIER_LOW,
    TIER_MEDIUM,
    VALID_KINDS,
    VAULT_DIRNAME,
    VAULT_SCHEMA,
    VaultError,
    VaultRouter,
    classify_output,
    collect_outputs,
    content_hash,
    route_cycle_outputs,
)

__all__ = [
    "INDEX_NAME",
    "TIER_DIRS",
    "TIER_HIGH",
    "TIER_LOW",
    "TIER_MEDIUM",
    "VALID_KINDS",
    "VAULT_DIRNAME",
    "VAULT_SCHEMA",
    "VaultError",
    "VaultRouter",
    "classify_output",
    "collect_outputs",
    "content_hash",
    "route_cycle_outputs",
]
