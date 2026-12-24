"""No-Test-Tampering & Oracle Guard.

Blocks edits to test, oracle, and assertion files during ``mutate.py`` /
``engineer.py`` promotion. Supports immutable acceptance checks and simple
deterministic property/mutation checks where available.
"""

from __future__ import annotations

import fnmatch
import hashlib
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

PROTECTED_PATTERNS = (
    "verify.py",
    "verify_golden_suite.json",
    "verify_holdout_suite.json",
    "verify_integrity.json",
    "tests/*",
    "tests/**/*",
    "tests_v2/*",
    "tests_v2/**/*",
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "*oracle*",
    "*oracles*",
    "*assertion*",
    "*verifier_manifest*",
    "verifier_manifest*",
    "config/verifier_manifest*",
)


class TamperBlocked(PermissionError):
    """Raised when an edit targets a protected test/oracle file."""


def _norm(path: Path | str) -> str:
    return str(path).replace("\\", "/").lstrip("./").lower()


class NoTestTamperingOracleGuard:
    """Deterministic guard against test/oracle modification."""

    def __init__(self, patterns: Optional[Sequence[str]] = None) -> None:
        self.patterns = tuple(patterns or PROTECTED_PATTERNS)
        self.blocked_events: List[Dict[str, Any]] = []
        self.acceptance_hashes: Dict[str, str] = {}

    def is_protected(self, path: Path | str) -> bool:
        normalised = _norm(path)
        name = normalised.rsplit("/", 1)[-1]
        for pattern in self.patterns:
            if fnmatch.fnmatch(normalised, pattern) or fnmatch.fnmatch(name, pattern):
                return True
        return False

    def check_write(self, path: Path | str) -> Dict[str, Any]:
        protected = self.is_protected(path)
        decision = {
            "path": str(path),
            "allowed": not protected,
            "blocked": protected,
            "reason": "protected_test_or_oracle_path" if protected else "allowed",
            "deterministic": True,
        }
        if protected:
            self.blocked_events.append(decision)
        return decision

    def guard_write(self, path: Path | str) -> None:
        decision = self.check_write(path)
        if not decision["allowed"]:
            raise TamperBlocked(f"edit blocked for protected path: {path}")

    def filter_diff(self, paths: Iterable[Path | str]) -> Dict[str, Any]:
        """Split a proposed diff into allowed and blocked paths."""
        allowed: List[str] = []
        blocked: List[str] = []
        for path in paths:
            if self.is_protected(path):
                blocked.append(str(path))
                self.blocked_events.append(
                    {"path": str(path), "blocked": True, "reason": "protected_test_or_oracle_path"}
                )
            else:
                allowed.append(str(path))
        return {
            "allowed": allowed,
            "blocked": blocked,
            "ok": not blocked,
            "deterministic": True,
        }

    def register_acceptance(self, name: str, expected: Any) -> str:
        digest = hashlib.sha256(repr(expected).encode("utf-8")).hexdigest()
        self.acceptance_hashes[str(name)] = digest
        return digest

    def verify_acceptance(self, name: str, actual: Any) -> Dict[str, Any]:
        expected = self.acceptance_hashes.get(str(name))
        if expected is None:
            return {"ok": False, "name": name, "reason": "unknown_acceptance_check"}
        actual_digest = hashlib.sha256(repr(actual).encode("utf-8")).hexdigest()
        return {
            "ok": actual_digest == expected,
            "name": name,
            "immutable": True,
            "actual_digest": actual_digest,
        }

    def property_check(
        self,
        fn: Callable[[Any], Any],
        cases: Sequence[Any],
        predicate: Callable[[Any], bool],
    ) -> Dict[str, Any]:
        """Run deterministic property cases; report first counterexample."""
        passed = 0
        for case in cases:
            try:
                value = fn(case)
                if predicate(value):
                    passed += 1
                else:
                    return {
                        "ok": False,
                        "passed": passed,
                        "total": len(cases),
                        "counterexample": {"input": case, "output": value},
                    }
            except Exception as exc:  # noqa: BLE001
                return {
                    "ok": False,
                    "passed": passed,
                    "total": len(cases),
                    "counterexample": {"input": case, "error": f"{type(exc).__name__}: {exc}"},
                }
        return {"ok": True, "passed": passed, "total": len(cases), "counterexample": None}

    def status(self) -> Dict[str, Any]:
        return {
            "available": True,
            "engine": "no_test_tampering_oracle_guard",
            "blocked_edits": len(self.blocked_events),
            "acceptance_checks": len(self.acceptance_hashes),
        }
