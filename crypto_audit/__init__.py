"""Local-only defensive crypto auditing for SASK.

Every submodule operates on local source code, in-memory deterministic test
vectors, and educational benchmarks capped at 128-bit toy RSA keys. Nothing in
this package opens a socket, resolves a host, reads a leaked credential list, or
touches a production key.

* :mod:`crypto_audit.static_scanner`  — AST (+ optional Bandit) weakness scanner.
* :mod:`crypto_audit.toy_benchmarks`  — classical ciphers, toy RSA, toy SPNs.
* :mod:`crypto_audit.formal_verifier` — optional Z3 bit-vector / state-machine checks.
* :mod:`crypto_audit.kernel_bench`    — deterministic primality/mod-exp/hash speed tests.
* :mod:`crypto_audit.emergency_inbox` — operator review queue for HIGH findings.
* :mod:`crypto_audit.cli`             — ``python -m crypto_audit.cli`` entrypoint.
"""

from __future__ import annotations

from .emergency_inbox import (
    EmergencyInbox,
    InboxError,
    STATUS_PENDING,
    route_high_findings,
)
from .formal_verifier import (
    verify_all,
    verify_state_machine,
    verify_with_z3,
    z3_available,
)
from .static_scanner import Finding, format_report, scan, scan_file, scan_source

__all__ = [
    "EmergencyInbox",
    "Finding",
    "InboxError",
    "STATUS_PENDING",
    "format_report",
    "route_high_findings",
    "scan",
    "scan_file",
    "scan_source",
    "verify_all",
    "verify_state_machine",
    "verify_with_z3",
    "z3_available",
]

MAX_TOY_RSA_BITS = 128
