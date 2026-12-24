"""Oracle helpers for SASK v2.0-autonomy.

The safe verifier provisioner lives in ``core.verifier_provisioner``; this
package keeps the ``engines/oracles/`` hook point available for cycle code.
"""

from __future__ import annotations

try:
    from core.verifier_provisioner import (  # type: ignore[import]
        VerifierProvisioner,
        SafeVerifierProvisioner,
        load_manifest,
        detect_skipped_unavailable,
        provision_verifier,
    )
except Exception:  # pragma: no cover - import safety
    VerifierProvisioner = None  # type: ignore[assignment]
    SafeVerifierProvisioner = None  # type: ignore[assignment]
    load_manifest = None  # type: ignore[assignment]
    detect_skipped_unavailable = None  # type: ignore[assignment]
    provision_verifier = None  # type: ignore[assignment]

__all__ = [
    "VerifierProvisioner",
    "SafeVerifierProvisioner",
    "load_manifest",
    "detect_skipped_unavailable",
    "provision_verifier",
]
