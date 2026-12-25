"""Closed-loop self-security and resilience layer.

Adapters: Decepticon (isolated red-team), Shannon (vulnerability discovery),
Strix (patch drafting and retest verification).  All execution is scope-gated,
secret-redacted, and subordinate to ``verify.py`` + the oracle guard.
"""

from .base import (
    REACHABILITY,
    SEVERITIES,
    STATUS_ERROR,
    STATUS_FAIL,
    STATUS_REJECTED,
    STATUS_SKIPPED,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    SecurityAdapter,
    SecurityResult,
    make_finding,
    make_patch,
    normalize_reachability,
    normalize_severity,
    redact_secrets,
    redact_text,
    sanitized_env,
    validate_scope,
)
from .decepticon_adapter import DecepticonAdapter
from .shannon_adapter import ShannonAdapter
from .strix_adapter import StrixAdapter
from .registry import (
    AdapterCollection,
    SecurityCatalog,
    SecurityRegistry,
    default_security_adapters,
)

__all__ = [
    "AdapterCollection",
    "DecepticonAdapter",
    "REACHABILITY",
    "SEVERITIES",
    "STATUS_ERROR",
    "STATUS_FAIL",
    "STATUS_REJECTED",
    "STATUS_SKIPPED",
    "STATUS_SUCCESS",
    "STATUS_TIMEOUT",
    "SecurityAdapter",
    "SecurityCatalog",
    "SecurityRegistry",
    "SecurityResult",
    "ShannonAdapter",
    "StrixAdapter",
    "default_security_adapters",
    "make_finding",
    "make_patch",
    "normalize_reachability",
    "normalize_severity",
    "redact_secrets",
    "redact_text",
    "sanitized_env",
    "validate_scope",
]
