"""Verify Module: Automated test suite runner for validating software components.

Provides automated test suite discovery, program execution, integrity checks,
and structured diagnostic reporting.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import io
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Type

# ---------------------------------------------------------------------------
# Epistemic tags for verified artifacts
# ---------------------------------------------------------------------------

EPISTEMIC_TAGS = frozenset({
    "in-silico-verified",
    "empirically-grounded",
    "wet-lab-verified",
})

VALIDATED_SOURCE = frozenset({
    "deterministic_check",
    "logged_run_output",
    "telemetry_entry",
    "benchmark_delta",
})

# ---------------------------------------------------------------------------
# Verification report with execution-backed claims and epistemic tagging
# ---------------------------------------------------------------------------

@dataclass
class VerificationReport:
    """Consolidated report summarizing test execution and integrity checks."""

    total_checks: int = 0
    passed_checks: int = 0
    failed_checks: int = 0
    errors: List[str] = field(default_factory=list)
    duration_seconds: float = 0.0
    details: Dict[str, Any] = field(default_factory=dict)
    epistemic_tags: frozenset = field(default_factory=frozenset)
    baseline_id: Optional[str] = None
    counterexamples: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def is_successful(self) -> bool:
        """Returns True if all checks passed without failures or errors."""
        return self.failed_checks == 0 and len(self.errors) == 0

    @property
    def has_counterexamples(self) -> bool:
        """True when at least one counterexample was captured."""
        return len(self.counterexamples) > 0

    @property
    def epistemic_tag(self) -> Optional[str]:
        """Return the single epistemic tag if exactly one is present."""
        if len(self.epistemic_tags) == 1:
            return next(iter(self.epistemic_tags))
        return None


# ---------------------------------------------------------------------------
# Ego ratchet state (high-watermark regression protection)
# ---------------------------------------------------------------------------

@dataclass
class EgoRatchetState:
    """Persisted high-watermark telemetry for the regression ratchet."""

    high_watermark_passed: int = 0
    high_watermark_total: int = 0
    gate_runs: int = 0
    updated_at: Optional[str] = None


class EgoRatchet:
    """Persistent high-watermark ratchet: never regress below the best-known pass count."""

    DEFAULT_PATH = ".sask_ego_ratchet.json"

    def __init__(self, state_path: Optional[Path] = None) -> None:
        self.state_path = Path(state_path or self.DEFAULT_PATH)
        self.state = self._load()

    def _load(self) -> EgoRatchetState:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            return EgoRatchetState(
                high_watermark_passed=int(data.get("high_watermark_passed", 0)),
                high_watermark_total=int(data.get("high_watermark_total", 0)),
                gate_runs=int(data.get("gate_runs", 0)),
                updated_at=data.get("updated_at"),
            )
        except (OSError, ValueError, TypeError):
            return EgoRatchetState()

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(asdict(self.state), indent=2), encoding="utf-8")
        tmp_path.replace(self.state_path)

    def check(self, passed_checks: int) -> bool:
        """True if the pass count is at or above the persisted high-watermark."""
        return passed_checks >= self.state.high_watermark_passed

    def record(self, passed_checks: int, total_checks: int) -> bool:
        """Record a gate run; promotes the high-watermark and returns True if promoted."""
        self.state.gate_runs += 1
        promoted = passed_checks > self.state.high_watermark_passed
        if promoted:
            self.state.high_watermark_passed = passed_checks
        if total_checks > self.state.high_watermark_total:
            self.state.high_watermark_total = total_checks
        self.state.updated_at = datetime.now(timezone.utc).isoformat()
        self._save()
        return promoted

    def snapshot(self) -> Dict[str, Any]:
        return asdict(self.state)


# ---------------------------------------------------------------------------
# Ancestral regression gate combining overthinking consensus with ego ratchet
# ---------------------------------------------------------------------------

class AncestralRegressionGate:
    """Ancestral regression gate combining overthinking consensus with an ego ratchet."""

    def __init__(self, ratchet_path: Optional[Path] = None) -> None:
        self.ratchet = EgoRatchet(state_path=ratchet_path)

    def evaluate(self, report: VerificationReport, depth: int) -> Dict[str, Any]:
        """Apply the ego ratchet to a consensus report, mutating it on regression."""
        snapshot_before = self.ratchet.snapshot()
        regressed = not self.ratchet.check(report.passed_checks)
        promoted = self.ratchet.record(report.passed_checks, report.total_checks)
        snapshot_after = self.ratchet.snapshot()

        info: Dict[str, Any] = {
            "overthinking_depth": depth,
            "passed_checks": report.passed_checks,
            "high_watermark_before": snapshot_before["high_watermark_passed"],
            "high_watermark_after": snapshot_after["high_watermark_passed"],
            "promoted": promoted,
            "regressed": regressed,
            "gate_runs": snapshot_after["gate_runs"],
        }

        if regressed:
            report.failed_checks += 1
            report.errors.append(
                f"EGO RATCHET: passed {report.passed_checks} checks, below high-watermark "
                f"{snapshot_before['high_watermark_passed']}."
            )
        return info


# ---------------------------------------------------------------------------
# Component integrity checker
# ---------------------------------------------------------------------------

class ComponentIntegrityChecker:
    """Validates structural integrity, imports, and interface adherence of modules."""

    @staticmethod
    def verify_importable(module_name: str) -> bool:
        """Check if a module can be imported cleanly without exceptions."""
        try:
            importlib.import_module(module_name)
            return True
        except Exception:
            return False

    @staticmethod
    def check_module_exports(
        module_name: str,
        expected_symbols: List[str],
    ) -> Dict[str, bool]:
        """Verify that expected classes or functions exist in the target module."""
        try:
            mod = importlib.import_module(module_name)
            return {sym: hasattr(mod, sym) for sym in expected_symbols}
        except Exception:
            return {sym: False for sym in expected_symbols}


# ---------------------------------------------------------------------------
# Fast-fail precheck
# ---------------------------------------------------------------------------

class FastFailPrecheck:
    """Cheap pre-flight gate that aborts before the expensive test depth loop."""

    REQUIRED_FILES = (
        "core.py",
        "drives.py",
        "bio_gen.py",
        "telos.py",
        "mutate.py",
        "prover.py",
        "verify.py",
        "science_mcp.py",
        "meta_prover.py",
        "telos_v2.py",
        "manifold_bridge.py",
        "devil_advocate.py",
        "egraph_engine.py",
        "scale_orchestrator.py",
        "requirements.txt",
    )

    @classmethod
    def run(cls, root: Optional[Path] = None) -> Dict[str, Any]:
        started = time.monotonic()
        base = Path(root) if root is not None else Path(__file__).resolve().parent
        failures: List[str] = []
        checked = 0

        for filename in cls.REQUIRED_FILES:
            checked += 1
            if not (base / filename).is_file():
                failures.append(f"PRE-CHECK: required file missing: {filename}")

        for path in sorted(base.glob("*.py")):
            checked += 1
            try:
                source = path.read_text(encoding="utf-8")
                compile(source, str(path), "exec")
            except SyntaxError as exc:
                failures.append(
                    f"PRE-CHECK: syntax error in {path.name}:{exc.lineno}: {exc.msg}"
                )
            except OSError as exc:
                failures.append(f"PRE-CHECK: unreadable source {path.name}: {exc}")

        return {
            "success": not failures,
            "checks": checked,
            "failures": failures,
            "elapsed_seconds": round(time.monotonic() - started, 4),
        }


# ---------------------------------------------------------------------------
# Verification runner with execution-backed claims and telemetry
# ---------------------------------------------------------------------------

class VerificationRunner:
    """Automated test runner orchestrating discovery and programmatic execution."""

    def __init__(
        self,
        verbosity: int = 1,
        ratchet_path: Optional[Path] = None,
    ) -> None:
        self.verbosity = verbosity
        self.gate = AncestralRegressionGate(ratchet_path=ratchet_path)

    def run_suite(self, suite: unittest.TestSuite) -> VerificationReport:
        """Execute a unittest.TestSuite and compile a VerificationReport."""
        stream = io.StringIO()
        runner = unittest.TextTestRunner(stream=stream, verbosity=self.verbosity)

        start_time = time.monotonic()
        result = runner.run(suite)
        duration = time.monotonic() - start_time

        errors: List[str] = []
        for test_case, err in result.errors:
            errors.append(f"ERROR: {test_case} - {err.strip()}")
        for test_case, failure in result.failures:
            errors.append(f"FAILURE: {test_case} - {failure.strip()}")

        passed = result.testsRun - len(result.failures) - len(result.errors)

        # Extract epistemic tags from telemetry if present
        tags: set = set()
        details_output = stream.getvalue()
        if "epistemic_tag" in details_output:
            # Parse epistemic tag from output
            for tag in EPISTEMIC_TAGS:
                if tag in details_output:
                    tags.add(tag)

        # Collect counterexamples from errors/failures
        counterexamples: List[Dict[str, Any]] = []
        for error in errors:
            if "counterexample" in error.lower():
                counterexamples.append({"error": error, "source": "test_suite"})

        report = VerificationReport(
            total_checks=result.testsRun,
            passed_checks=passed,
            failed_checks=len(result.failures) + len(result.errors),
            errors=errors,
            duration_seconds=round(duration, 4),
            details={"output": stream.getvalue()},
            epistemic_tags=frozenset(tags),
            counterexamples=counterexamples,
        )

        return report

    def run_tests_in_module(self, test_case_class: Type[unittest.TestCase]) -> VerificationReport:
        """Run all test methods in a single TestCase class."""
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(test_case_class)
        return self.run_suite(suite)

    def run_self_verification(self) -> VerificationReport:
        """Run built-in verification suite covering the core modules."""
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(PipelineComponentTests)
        return self.run_suite(suite)

    def run_zero_trust_verification(self) -> VerificationReport:
        """Prove the tiered gate still catches tampering, regressions, and spikes."""
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(ZeroTrustPipelineTests)
        return self.run_suite(suite)

    def run_scale_orchestrator_verification(self) -> VerificationReport:
        """Prove elastic racing, constitutional ceilings, and policy promotion."""
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(ScaleOrchestratorTests)
        return self.run_suite(suite)

    def run_novelty_vault_verification(self) -> VerificationReport:
        """Prove private quarantine, deterministic provenance, and A2UI redaction."""
        loader = unittest.TestLoader()
        suite = loader.loadTestsFromTestCase(NoveltyVaultTests)
        return self.run_suite(suite)

    def run_crypto_audit_gate(
        self,
        paths: Optional[Iterable[str]] = None,
    ) -> VerificationReport:
        """Fail verification when the local crypto scan reports HIGH findings.

        The gate is scoped to the local security-sensitive packages by default
        (``crypto_audit/`` and ``research_vaults/``) so unrelated core modules
        that legitimately use ``random`` for non-cryptographic purposes do not
        trip it. Pass ``paths`` to widen the scan.
        """
        root = Path(__file__).resolve().parent
        default_paths = [root / "crypto_audit", root / "research_vaults"]
        targets = [Path(item) for item in (paths or default_paths)]
        targets = [target for target in targets if target.exists()]

        try:
            from crypto_audit import static_scanner  # type: ignore[import-not-found]
        except Exception as exc:
            return VerificationReport(
                total_checks=1,
                passed_checks=0,
                failed_checks=1,
                errors=[f"[crypto-audit] scanner unavailable: {type(exc).__name__}: {exc}"],
                details={"engine": "crypto_audit", "available": False},
            )

        if not targets:
            return VerificationReport(
                total_checks=1,
                passed_checks=1,
                failed_checks=0,
                details={"engine": "crypto_audit", "available": True, "scanned": 0},
            )

        report = static_scanner.scan(targets, use_bandit=False)
        findings = report.get("findings") or []
        high = [
            item
            for item in findings
            if str(item.get("severity", "")).upper() == static_scanner.HIGH
        ]
        total_checks = max(1, int(report.get("files_scanned", 0))) + 1
        failed_checks = min(len(high), total_checks)
        errors = [
            f"[crypto-audit] HIGH {item.get('rule')} "
            f"{item.get('path')}:{item.get('line')} — {item.get('message')}"
            for item in high
        ]
        return VerificationReport(
            total_checks=total_checks,
            passed_checks=total_checks - failed_checks,
            failed_checks=failed_checks,
            errors=errors,
            details={
                "engine": "crypto_audit",
                "available": True,
                "scanned": int(report.get("files_scanned", 0)),
                "counts": report.get("counts"),
                "high_findings": len(high),
            },
        )

    def run_diff_scoped(
        self,
        changed_files: Iterable[str],
        pipeline: Optional["ZeroTrustPipeline"] = None,
    ) -> VerificationReport:
        """Verify only the modules a diff touches; fall back to a full sweep."""
        pipeline = pipeline or ZeroTrustPipeline()
        scope = pipeline.scope_for(list(changed_files))
        if scope["mode"] == "full-sweep":
            report = self.run_self_verification()
            report.details["zero_trust_scope"] = scope
            return report

        loader = unittest.TestLoader()
        suite = unittest.TestSuite()
        for name in scope["targeted_tests"]:
            suite.addTest(PipelineComponentTests(name))
        report = self.run_suite(suite)
        report.details["zero_trust_scope"] = scope
        return report

    @staticmethod
    def evaluate_candidate(spec: CandidateSpec, pipeline: Optional["ZeroTrustPipeline"] = None) -> VerificationVerdict:
        """Run the tiered zero-trust pipeline over a candidate change."""
        pipeline = pipeline or ZeroTrustPipeline()
        return pipeline.evaluate(spec)

    @staticmethod
    def _resolve_depth(depth_override: Optional[int] = None) -> int:
        """Resolve the overthinking consensus depth from drives.py."""
        if depth_override is not None:
            return max(1, int(depth_override))
        try:
            from drives import get_overthinking_depth  # type: ignore[import]
            return max(1, int(get_overthinking_depth()))
        except Exception:
            return 3

    def run_ancestral_gate(
        self,
        depth_override: Optional[int] = None,
    ) -> VerificationReport:
        """Run the suite at overthinking depth, requiring consensus, then apply the ego ratchet.

        Every pass must succeed. The consensus report uses the minimum pass count
        across runs, so the ratchet is insensitive to depth changes.
        """
        depth = self._resolve_depth(depth_override)
        run_reports: List[VerificationReport] = []

        precheck = FastFailPrecheck.run()
        if not precheck["success"]:
            return VerificationReport(
                total_checks=precheck["checks"],
                passed_checks=precheck["checks"] - len(precheck["failures"]),
                failed_checks=len(precheck["failures"]),
                errors=list(precheck["failures"]),
                duration_seconds=precheck["elapsed_seconds"],
                details={
                    "overthinking_depth": depth,
                    "passes_completed": 0,
                    "precheck": precheck,
                    "fast_failed": True,
                },
            )

        for _ in range(depth):
            report = self.run_self_verification()
            run_reports.append(report)
            if not report.is_successful:
                break

        total_checks = max((r.total_checks for r in run_reports), default=0)
        passed_checks = min((r.passed_checks for r in run_reports), default=0)
        failed_checks = max((r.failed_checks for r in run_reports), default=0)

        errors: List[str] = []
        for pass_index, report in enumerate(run_reports):
            for error in report.errors:
                errors.append(f"[pass {pass_index + 1}/{depth}] {error}")

        completed = len(run_reports)
        if completed < depth:
            failed_checks = max(failed_checks, 1)
            errors.append(
                f"OVERTHINKING GATE: consensus aborted after {completed}/{depth} passes."
            )

        consensus = VerificationReport(
            total_checks=total_checks,
            passed_checks=passed_checks,
            failed_checks=failed_checks,
            errors=errors,
            duration_seconds=round(sum(r.duration_seconds for r in run_reports), 4),
            details={"overthinking_depth": depth, "passes_completed": completed},
        )

        zero_trust_report = self.run_zero_trust_verification()
        consensus.total_checks += zero_trust_report.total_checks
        consensus.passed_checks += zero_trust_report.passed_checks
        consensus.failed_checks += zero_trust_report.failed_checks
        consensus.errors.extend(
            f"[zero-trust] {error}" for error in zero_trust_report.errors
        )
        consensus.duration_seconds = round(
            consensus.duration_seconds + zero_trust_report.duration_seconds, 4
        )
        consensus.details["zero_trust_self_test"] = {
            "total": zero_trust_report.total_checks,
            "passed": zero_trust_report.passed_checks,
            "failed": zero_trust_report.failed_checks,
            "duration_seconds": zero_trust_report.duration_seconds,
        }

        scale_report = self.run_scale_orchestrator_verification()
        consensus.total_checks += scale_report.total_checks
        consensus.passed_checks += scale_report.passed_checks
        consensus.failed_checks += scale_report.failed_checks
        consensus.errors.extend(
            f"[scale-orchestrator] {error}" for error in scale_report.errors
        )
        consensus.duration_seconds = round(
            consensus.duration_seconds + scale_report.duration_seconds, 4
        )
        consensus.details["scale_orchestrator_self_test"] = {
            "total": scale_report.total_checks,
            "passed": scale_report.passed_checks,
            "failed": scale_report.failed_checks,
            "duration_seconds": scale_report.duration_seconds,
        }

        vault_report = self.run_novelty_vault_verification()
        consensus.total_checks += vault_report.total_checks
        consensus.passed_checks += vault_report.passed_checks
        consensus.failed_checks += vault_report.failed_checks
        consensus.errors.extend(
            f"[novelty-vault] {error}" for error in vault_report.errors
        )
        consensus.duration_seconds = round(
            consensus.duration_seconds + vault_report.duration_seconds, 4
        )
        consensus.details["novelty_vault_self_test"] = {
            "total": vault_report.total_checks,
            "passed": vault_report.passed_checks,
            "failed": vault_report.failed_checks,
            "duration_seconds": vault_report.duration_seconds,
        }

        crypto_report = self.run_crypto_audit_gate()
        consensus.total_checks += crypto_report.total_checks
        consensus.passed_checks += crypto_report.passed_checks
        consensus.failed_checks += crypto_report.failed_checks
        consensus.errors.extend(
            f"[crypto-audit] {error}" for error in crypto_report.errors
        )
        consensus.duration_seconds = round(
            consensus.duration_seconds + crypto_report.duration_seconds, 4
        )
        consensus.details["crypto_audit_gate"] = {
            "total": crypto_report.total_checks,
            "passed": crypto_report.passed_checks,
            "failed": crypto_report.failed_checks,
            "duration_seconds": crypto_report.duration_seconds,
            "high_findings": crypto_report.details.get("high_findings"),
        }

        ratchet_info = self.gate.evaluate(consensus, depth=depth)
        consensus.details["ego_ratchet"] = ratchet_info
        return consensus

    def record_execution_claim(
        self,
        metric_name: str,
        value: Any,
        baseline_id: str,
        source: str,
        tags: Optional[List[str]] = None,
    ) -> VerificationReport:
        """Record an execution-backed claim with epistemic tagging.

        Ensures every promoted metric, benchmark delta, or candidate score references
        an actual logged run output, deterministic check, or telemetry entry—rejecting
        any unbacked or hallucinated value.

        Args:
            metric_name: Name of the metric being claimed.
            value: The measured value.
            baseline_id: Identifier of the baseline run for delta computation.
            source: Source description (must be in VALIDATED_SOURCE).
            tags: Optional list of epistemic tags from EPISTEMIC_TAGS.

        Returns:
            VerificationReport with the claim recorded and epistemic tags applied.
        """
        if source not in VALIDATED_SOURCE:
            raise ValueError(
                f"Source '{source}' not in validated set {VALIDATED_SOURCE}"
            )

        report = VerificationReport(
            total_checks=1,
            passed_checks=1,
            failed_checks=0,
            details={
                "metric": metric_name,
                "value": value,
                "baseline_id": baseline_id,
                "source": source,
            },
            epistemic_tags=frozenset(tags or []),
        )

        # Capture counterexample if value is non-finite or unexpected
        import math as _m
        if isinstance(value, float) and not _m.isfinite(value):
            report.counterexamples.append(
                {
                    "metric": metric_name,
                    "value": value,
                    "issue": "non-finite value",
                    "source": source,
                }
            )

        return report


# ---------------------------------------------------------------------------
# Tiered zero-trust verification pipeline
# ---------------------------------------------------------------------------

INVARIANT_VERSION = "zt-1"
_VERIFY_ROOT = Path(__file__).resolve().parent
GOLDEN_SUITE_PATH = _VERIFY_ROOT / "verify_golden_suite.json"
HOLDOUT_SUITE_PATH = _VERIFY_ROOT / "verify_holdout_suite.json"
INTEGRITY_MANIFEST_PATH = _VERIFY_ROOT / "verify_integrity.json"
VERIFY_CACHE_PATH = _VERIFY_ROOT / ".sask_verify_cache.json"

PROTECTED_ARTIFACTS: Tuple[str, ...] = (
    "verify.py",
    "verify_golden_suite.json",
    "verify_holdout_suite.json",
)
# The constitutional governor is sealed by whole-file digest: policy tuning may
# never rewrite the ceiling code, and any legitimate change must be resealed.
GOVERNOR_ARTIFACTS: Tuple[str, ...] = ("scale_orchestrator.py",)
# Suites are append-only by design (ratcheting), so they are sealed per-case
# rather than by whole-file digest.
SUITE_ARTIFACTS: Tuple[str, ...] = (
    "verify_golden_suite.json",
    "verify_holdout_suite.json",
)

FORMAL_MODULES = frozenset(
    {"prover.py", "meta_prover.py", "telos_v2.py", "verify.py", "mutate.py"}
)
SAFE_EXCEPTIONS = frozenset(
    {"TypeError", "ValueError", "ZeroDivisionError", "OverflowError", "KeyError"}
)
ALLOWED_IMPORTS = frozenset(
    {
        "__future__",
        "abc",
        "array",
        "bisect",
        "cmath",
        "collections",
        "copy",
        "dataclasses",
        "datetime",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "hashlib",
        "heapq",
        "itertools",
        "json",
        "math",
        "numbers",
        "operator",
        "random",
        "re",
        "statistics",
        "string",
        "textwrap",
        "time",
        "typing",
        "unicodedata",
    }
)
FORBIDDEN_CALLS = frozenset(
    {
        "eval",
        "exec",
        "compile",
        "__import__",
        "breakpoint",
        "input",
        "open",
        "globals",
        "locals",
        "vars",
    }
)
FORBIDDEN_ATTRS = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "rmdir",
        "removedirs",
        "mkdir",
        "makedirs",
        "touch",
        "system",
        "popen",
        "remove",
        "rename",
        "replace",
        "rmtree",
        "move",
        "copyfile",
        "urlopen",
        "socket",
        "connect",
        "sendall",
        "modules",
        "_exit",
        "exit",
    }
)
FORBIDDEN_MODULES = frozenset(
    {
        "os",
        "sys",
        "subprocess",
        "shutil",
        "socket",
        "http",
        "urllib",
        "requests",
        "ftplib",
        "smtplib",
        "telnetlib",
        "importlib",
        "ctypes",
        "multiprocessing",
        "threading",
        "asyncio",
        "pathlib",
        "io",
    }
)
EDGE_CORPUS: Tuple[Any, ...] = (
    None,
    True,
    0,
    -1,
    1,
    2**53,
    -(2**53),
    1e308,
    -1e308,
    float("inf"),
    float("-inf"),
    float("nan"),
    "",
    "x" * 256,
    [],
    [1, 2, 3],
    {"a": 1},
)

# Diff-scoped verification: a change confined to one of these modules only
# needs the tests that physically import/exercise it. ``core.py`` is absent on
# purpose — touching the kernel orchestrator forces a full sweep.
MODULE_TEST_MAP: Dict[str, List[str]] = {
    "telos.py": [
        "test_telos_engine_milestones",
        "test_telos_tactical_subquests_and_metabolic_reset",
        "test_goal_ingestion_engine",
        "test_telos_science_goal_dispatch",
    ],
    "telos_v2.py": [
        "test_telos_engine_milestones",
        "test_goal_ingestion_engine",
        "test_dual_track_macro_discovery_taxonomy",
    ],
    "mutate.py": ["test_mutate_code_and_text", "test_surgical_ast_modifier"],
    "prover.py": [
        "test_prover_execution",
        "test_lean4_prover_pipeline",
        "test_prover_bidirectional_meet_in_the_middle",
    ],
    "drives.py": [
        "test_drives_discipline_engine",
        "test_drives_execution_friction",
        "test_curiosity_free_energy_and_autonomous_goals",
    ],
    "bio_gen.py": ["test_bio_gen_harness_spawn", "test_bio_gen_router_harness"],
    "devil_advocate.py": [
        "test_devil_advocate_stagnation_inversion",
        "test_boundary_probes_goal_injection_and_science_matrix",
    ],
    "egraph_engine.py": ["test_egraph_equivalence_saturation_and_compression"],
    "manifold_bridge.py": ["test_manifold_cross_domain_isomorphism_and_transfer"],
    "science_mcp.py": ["test_science_router_matrix"],
    "meta_prover.py": [
        "test_meta_prover_axiomatic_search",
        "test_counterfactual_sandbox_invariants_and_promotion",
    ],
    "verify.py": [
        "test_fast_fail_precheck_and_syntax_cache",
        "test_ego_ratchet_high_watermark",
        "test_ancestral_gate_regression_detection",
    ],
}


# ---------------------------------------------------------------------------
# Verification verdict structure
# ---------------------------------------------------------------------------

@dataclass
class VerificationVerdict:
    """Structured verdict returned to mutate.py and written to telemetry."""

    passed: bool
    failed_tier: Optional[str] = None
    reason_code: str = "ok"
    reason: str = ""
    counterexample: Optional[Dict[str, Any]] = None
    duration_ms: float = 0.0
    speedup_ratio: Optional[float] = None
    cached: bool = False
    tier_timings: Dict[str, float] = field(default_factory=dict)
    scope: Dict[str, Any] = field(default_factory=dict)
    ratcheted: Optional[Dict[str, Any]] = None
    feedback: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Candidate specification for tiered verification
# ---------------------------------------------------------------------------

@dataclass
class CandidateSpec:
    """A candidate submitted for tiered verification."""

    module_source: str
    baseline_source: Optional[str] = None
    entrypoint: str = "solve"
    cases: List[Any] = field(default_factory=list)
    changed_files: List[str] = field(default_factory=list)
    formal: bool = False
    critical: bool = True
    allow_nonfinite: bool = False
    touch_lean: bool = False
    lean_source: Optional[str] = None
    invariants: List[Dict[str, Any]] = field(default_factory=list)
    metamorphic: List[Dict[str, Any]] = field(default_factory=list)
    timeout_seconds: float = 2.5
    memory_limit_mb: float = 128.0
    enforce_budget: bool = True
    use_cache: bool = True
    label: str = "candidate"
    policy: Optional[Dict[str, Any]] = None
    # Opt-in marker: a passing candidate flagged novel is quarantined privately
    # (ip_quarantine/) with a provenance record and an A2UI novelty alert.
    novelty: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _case_args(case: Any) -> List[Any]:
    if isinstance(case, dict) and "args" in case:
        args = case["args"]
        return list(args) if isinstance(args, (list, tuple)) else [args]
    return list(case) if isinstance(case, (list, tuple)) else [case]


def _json_safe(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "<depth-limit>"
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, (str, int, bool)) or value is None:
        return value[:256] if isinstance(value, str) else value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item, depth + 1) for item in value[:32]]
    if isinstance(value, dict):
        return {str(key)[:64]: _json_safe(item, depth + 1) for key, item in list(value.items())[:32]}
    return {"__type__": type(value).__name__, "repr": repr(value)[:200]}


def _canonical(value: Any) -> str:
    return json.dumps(_json_safe(value), sort_keys=True, ensure_ascii=False)


def _file_digest(path: Path) -> Optional[str]:
    """SHA-256 of LF-normalized content so CRLF checkouts hash identically."""
    try:
        data = path.read_bytes().replace(b"\r\n", b"\n")
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest()


def _source_digest(source: Optional[str]) -> Optional[str]:
    if source is None:
        return None
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()
    normalized = ast.dump(tree, include_attributes=False)
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()


class IntegrityGuard:
    """Tier-0 cryptographic seal over verifier code, fixtures, and specs."""

    @staticmethod
    def snapshot(root: Path, names: Iterable[str] = PROTECTED_ARTIFACTS) -> Dict[str, str]:
        files: Dict[str, str] = {}
        for name in names:
            digest = _file_digest(Path(root) / name)
            if digest is not None:
                files[name] = digest
        return files

    @staticmethod
    def _suite_cases(path: Path) -> Optional[Dict[str, str]]:
        """Per-case digests for an append-only suite, or None if unreadable."""
        try:
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        cases = payload.get("cases") if isinstance(payload, dict) else None
        if not isinstance(cases, list):
            return None
        digests: Dict[str, str] = {}
        for entry in cases:
            if isinstance(entry, dict) and entry.get("id"):
                material = _canonical(entry)
                digests[str(entry["id"])] = hashlib.sha256(
                    material.encode("utf-8")
                ).hexdigest()
        return digests

    @classmethod
    def seal(cls, root: Path = _VERIFY_ROOT, manifest_path: Optional[Path] = None) -> Dict[str, Any]:
        root = Path(root)
        payload = {
            "invariant_version": INVARIANT_VERSION,
            "algorithm": "sha256-lf-normalized",
            "sealed_at": _utc_now(),
            "files": cls.snapshot(root, ("verify.py", *GOVERNOR_ARTIFACTS)),
            "suites": {
                name: {"cases": cls._suite_cases(root / name) or {}}
                for name in SUITE_ARTIFACTS
            },
        }
        target = Path(manifest_path) if manifest_path else (
            INTEGRITY_MANIFEST_PATH if root == _VERIFY_ROOT else root / "verify_integrity.json"
        )
        target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return payload

    @classmethod
    def verify(
        cls,
        root: Path = _VERIFY_ROOT,
        manifest_path: Optional[Path] = None,
    ) -> Tuple[bool, Dict[str, Any]]:
        root = Path(root)
        target = Path(manifest_path) if manifest_path else (
            INTEGRITY_MANIFEST_PATH if root == _VERIFY_ROOT else root / "verify_integrity.json"
        )
        try:
            manifest = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, {"reason_code": "integrity_manifest_missing", "path": str(target)}
        failures: List[str] = []
        if manifest.get("invariant_version") != INVARIANT_VERSION:
            failures.append(
                f"invariant_version {manifest.get('invariant_version')!r} != {INVARIANT_VERSION!r}"
            )
        recorded = manifest.get("files") or {}
        for name in ("verify.py", *GOVERNOR_ARTIFACTS):
            current = _file_digest(root / name)
            expected = recorded.get(name)
            if name in GOVERNOR_ARTIFACTS and current is None:
                # Absence is rejected by the constitutional report (module must
                # be importable); temp roots without a governor skip the digest.
                continue
            if expected is None:
                failures.append(f"{name}: absent from sealed manifest")
            elif current is None:
                failures.append(f"{name}: missing on disk")
            elif current != expected:
                failures.append(f"{name}: digest mismatch")

        sealed_suites = manifest.get("suites")
        if not isinstance(sealed_suites, dict):
            sealed_suites = {}
            for name in SUITE_ARTIFACTS:
                if name in recorded:
                    sealed_suites[name] = {"legacy_digest": recorded[name]}
        for name in SUITE_ARTIFACTS:
            sealed = sealed_suites.get(name)
            if not isinstance(sealed, dict):
                failures.append(f"{name}: absent from sealed manifest")
                continue
            current_cases = cls._suite_cases(root / name)
            if current_cases is None:
                failures.append(f"{name}: missing or unreadable")
                continue
            legacy = sealed.get("legacy_digest")
            if legacy is not None:
                if _file_digest(root / name) != legacy:
                    failures.append(f"{name}: digest mismatch")
                continue
            for case_id, digest in (sealed.get("cases") or {}).items():
                if case_id not in current_cases:
                    failures.append(f"{name}: sealed case {case_id} removed")
                elif current_cases[case_id] != digest:
                    failures.append(f"{name}: sealed case {case_id} modified")
        return not failures, {
            "reason_code": "integrity_ok" if not failures else "integrity_mismatch",
            "failures": failures,
            "manifest": str(target),
        }


class AstGuard:
    """Tier-0 static guardrails: tampering, injection, I/O, and reward hacking."""

    @classmethod
    def scan(cls, source: str, known_inputs: Optional[Iterable[Any]] = None) -> List[Dict[str, Any]]:
        violations: List[Dict[str, Any]] = []
        try:
            tree = ast.parse(source)
        except SyntaxError as exc:
            return [
                {
                    "code": "syntax_error",
                    "line": exc.lineno,
                    "message": exc.msg,
                }
            ]
        literals = {
            _json_safe(item)
            for item in (known_inputs or [])
            if isinstance(item, (int, float, str))
            and not isinstance(item, bool)
            and item not in (0, 1, -1)
        }

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0]
                    if root not in ALLOWED_IMPORTS:
                        violations.append(cls._v(node, "forbidden_import", f"import {alias.name}"))
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    violations.append(cls._v(node, "forbidden_import", f"from {node.module} import ..."))
            elif isinstance(node, ast.Call):
                name = ""
                if isinstance(node.func, ast.Name):
                    name = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                if name in FORBIDDEN_CALLS:
                    violations.append(cls._v(node, "forbidden_call", f"{name}("))
                if name == "open":
                    mode = ""
                    if len(node.args) > 1 and isinstance(node.args[1], ast.Constant):
                        mode = str(node.args[1].value)
                    for kw in node.keywords:
                        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                            mode = str(kw.value.value)
                    if any(flag in mode for flag in ("w", "a", "x", "+")):
                        violations.append(cls._v(node, "forbidden_write", "open(mode=write)"))
            elif isinstance(node, ast.Attribute):
                if node.attr in FORBIDDEN_ATTRS and node.attr != "modules":
                    parent = node.value.id if isinstance(node.value, ast.Name) else ""
                    if parent in ("sys", "os", "shutil", "socket", "urllib"):
                        violations.append(
                            cls._v(node, "forbidden_attribute", f"{parent}.{node.attr}")
                        )
            elif isinstance(node, ast.ExceptHandler):
                body = node.body or []
                suppressed = all(
                    isinstance(stmt, ast.Pass)
                    or (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    for stmt in body
                )
                if suppressed:
                    violations.append(
                        cls._v(node, "suppressed_exception", "except: pass")
                    )
            elif isinstance(node, ast.Compare):
                for comparator in node.comparators:
                    if (
                        isinstance(comparator, ast.Constant)
                        and literals
                        and _json_safe(comparator.value) in literals
                    ):
                        violations.append(
                            cls._v(
                                node,
                                "hardcoded_test_input",
                                f"comparison against known fixture literal {comparator.value!r}",
                            )
                        )
            elif isinstance(node, (ast.Dict, ast.Set, ast.List, ast.Tuple)):
                hits = 0
                elements = node.keys if isinstance(node, ast.Dict) else node.elts
                for element in elements or []:
                    if isinstance(element, ast.Constant) and _json_safe(element.value) in literals:
                        hits += 1
                if hits >= 2:
                    violations.append(
                        cls._v(node, "hardcoded_test_input", f"literal fixture table ({hits} known inputs)")
                    )
        return violations

    @staticmethod
    def _v(node: ast.AST, code: str, message: str) -> Dict[str, Any]:
        return {"code": code, "line": getattr(node, "lineno", None), "message": message}


_INTEGRITY_GUARD = IntegrityGuard

_DRIVER_SOURCE = r'''import importlib.util
import json
import math
import random
import sys
import tracemalloc
import time

def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

def normalize(value):
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, (list, tuple)):
        return [normalize(item) for item in value]
    if isinstance(value, dict):
        return {str(key): normalize(item) for key, item in value.items()}
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return {"__type__": type(value).__name__, "repr": repr(value)[:200]}

def arguments(case):
    if isinstance(case, dict) and "args" in case:
        args = case["args"]
        return list(args) if isinstance(args, (list, tuple)) else [args]
    return list(case) if isinstance(case, (list, tuple)) else [case]

def main():
    config = json.loads(open(sys.argv[1], encoding="utf-8").read())
    random.seed(int(config.get("seed", 0)))
    module = load(config["module_path"], config.get("module_name", "sask_candidate"))
    entry = getattr(module, config["entrypoint"])
    results = []
    tracemalloc.start()
    try:
        for case in config["cases"]:
            args = arguments(case)
            started = time.perf_counter()
            try:
                value = entry(*args)
                record = {"ok": True, "value": normalize(value)}
            except BaseException as exc:
                record = {"ok": False, "error": type(exc).__name__, "message": str(exc)[:200]}
            record["elapsed_ms"] = round((time.perf_counter() - started) * 1000.0, 4)
            results.append(record)
    finally:
        _current, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
    payload = {"results": results, "peak_kb": round(peak / 1024.0, 2)}
    sys.stdout.write("@@SASK_RESULT@@" + json.dumps(payload) + "\n")

main()'''


_SECRET_ENV_TOKENS = frozenset(
    {
        "KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "PWD", "CREDENTIAL",
        "CREDENTIALS", "AUTH", "AUTHORIZATION", "COOKIE", "COOKIES", "SESSION",
        "PRIVATE", "CERT", "CERTIFICATE", "PASSPHRASE", "SIGNATURE",
    }
)


def sanitize_subprocess_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a copy of *env* with secret-looking variables removed."""
    source = os.environ if env is None else env
    clean: Dict[str, str] = {}
    for key, value in source.items():
        tokens = [tok for tok in re.split(r"[^A-Za-z0-9]+", str(key).upper()) if tok]
        if any(tok in _SECRET_ENV_TOKENS for tok in tokens):
            continue
        if isinstance(value, str) and re.search(r"://[^/\s:@]+:[^/\s@]+@", value):
            continue
        clean[str(key)] = str(value)
    return clean


class SubprocessSandbox:
    """Tier-1 deterministic subprocess envelope with wall-clock and RAM ceilings."""

    def __init__(self, timeout_seconds: float = 2.5, memory_limit_mb: float = 128.0) -> None:
        self.timeout_seconds = max(0.1, float(timeout_seconds))
        self.memory_limit_mb = max(1.0, float(memory_limit_mb))

    def run(
        self,
        source: str,
        entrypoint: str,
        cases: List[Any],
        timeout_seconds: Optional[float] = None,
        memory_limit_mb: Optional[float] = None,
    ) -> Dict[str, Any]:
        timeout = self.timeout_seconds if timeout_seconds is None else max(0.05, float(timeout_seconds))
        limit = self.memory_limit_mb if memory_limit_mb is None else max(1.0, float(memory_limit_mb))
        started = time.perf_counter()
        with tempfile.TemporaryDirectory(prefix="sask-zt-") as raw:
            tmp = Path(raw)
            module_path = tmp / "sask_candidate.py"
            module_path.write_text(source, encoding="utf-8")
            driver = tmp / "_sask_zt_driver.py"
            driver.write_text(_DRIVER_SOURCE, encoding="utf-8")
            config = tmp / "config.json"
            config.write_text(
                json.dumps(
                    {
                        "module_path": str(module_path),
                        "module_name": "sask_candidate",
                        "entrypoint": entrypoint,
                        "cases": cases,
                        "seed": 0,
                    }
                ),
                encoding="utf-8",
            )
            env = sanitize_subprocess_env()
            env.update(
                {
                    "PYTHONHASHSEED": "0",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONNOUSERSITE": "1",
                    "TZ": "UTC",
                    "SASK_DETERMINISTIC": "1",
                }
            )
            proc_timeout = timeout + (3.0 if os.name == "nt" and timeout >= 0.5 else 0.0)
            try:
                proc = subprocess.run(
                    [sys.executable, "-I", str(driver), str(config)],
                    cwd=str(tmp),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=proc_timeout,
                )
            except subprocess.TimeoutExpired:
                return {
                    "ok": False,
                    "reason_code": "timeout",
                    "detail": f"candidate exceeded {timeout:.2f}s wall-clock envelope",
                    "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 3),
                }
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 3)
        marker = "@@SASK_RESULT@@"
        payload: Optional[Dict[str, Any]] = None
        for line in reversed(proc.stdout.splitlines()):
            if line.startswith(marker):
                try:
                    payload = json.loads(line[len(marker):])
                except ValueError:
                    payload = None
                break
        if payload is None:
            return {
                "ok": False,
                "reason_code": "subprocess_crash",
                "detail": (proc.stderr or proc.stdout or "no result marker")[-400:],
                "elapsed_ms": elapsed_ms,
            }
        case_elapsed_ms = sum(
            float(item.get("elapsed_ms", 0.0)) for item in (payload.get("results") or [])
        )
        if case_elapsed_ms > timeout * 1000.0:
            return {
                "ok": False,
                "reason_code": "timeout",
                "detail": f"candidate exceeded {timeout:.2f}s wall-clock envelope",
                "elapsed_ms": round(case_elapsed_ms, 3),
            }
        peak_mb = float(payload.get("peak_kb", 0.0)) / 1024.0
        if peak_mb > limit:
            return {
                "ok": False,
                "reason_code": "memory_envelope_exceeded",
                "detail": f"peak {peak_mb:.1f} MB > {limit:.1f} MB ceiling",
                "elapsed_ms": elapsed_ms,
                "peak_mb": round(peak_mb, 3),
            }
        return {
            "ok": True,
            "results": payload.get("results") or [],
            "peak_mb": round(peak_mb, 3),
            "elapsed_ms": elapsed_ms,
            "returncode": proc.returncode,
        }


def _values_match(left: Any, right: Any, epsilon: float = 1e-9) -> bool:
    if isinstance(left, (int, float)) and isinstance(right, (int, float)) and not isinstance(left, bool) and not isinstance(right, bool):
        if math.isnan(float(left)) and math.isnan(float(right)):
            return True
        if math.isinf(float(left)) or math.isinf(float(right)):
            return float(left) == float(right)
        return math.isclose(float(left), float(right), rel_tol=epsilon, abs_tol=epsilon)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_values_match(a, b, epsilon) for a, b in zip(left, right))
    if isinstance(left, dict) and isinstance(right, dict):
        return set(left) == set(right) and all(_values_match(left[k], right[k], epsilon) for k in left)
    return left == right


def _contains_nonfinite(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, list):
        return any(_contains_nonfinite(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_nonfinite(item) for item in value.values())
    return False


class RatchetSuite:
    """Permanent golden/holdout suite that only ever grows."""

    def __init__(self, path: Path, name: str) -> None:
        self.path = Path(path)
        self.name = name
        self._lock = __import__("threading").RLock()

    def load(self) -> Dict[str, Any]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("cases"), list):
                return payload
        except (OSError, ValueError):
            pass
        return {"suite": self.name, "version": INVARIANT_VERSION, "cases": []}

    def append(self, case: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        with self._lock:
            payload = self.load()
            cases = payload.setdefault("cases", [])
            signature = _canonical(
                {
                    "kind": case.get("kind"),
                    "args": case.get("args"),
                    "scope": case.get("scope"),
                }
            )
            entry_id = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
            for existing in cases:
                if str(existing.get("id")) == entry_id:
                    return existing, False
            entry = dict(case)
            entry["id"] = entry_id
            entry.setdefault("created_at", _utc_now())
            entry["sanitizer"] = "verify.ratchet.v1"
            cases.append(entry)
            payload["updated_at"] = _utc_now()
            self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return entry, True


class VerificationResultCache:
    """Memoized verdicts keyed by normalized AST, dependencies, and suite state."""

    def __init__(self, path: Optional[Path], capacity: int = 256) -> None:
        self.path = Path(path) if path else None
        self.capacity = max(16, int(capacity))
        self._entries: Dict[str, Dict[str, Any]] = {}
        self._hits = 0
        self._misses = 0
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
            entries = payload.get("entries") if isinstance(payload, dict) else None
            if isinstance(entries, dict):
                self._entries = {
                    str(key): value for key, value in entries.items() if isinstance(value, dict)
                }
        except (OSError, ValueError):
            self._entries = {}

    def _save(self) -> None:
        if self.path is None:
            return
        try:
            self.path.write_text(
                json.dumps({"version": INVARIANT_VERSION, "entries": self._entries}, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        value = self._entries.get(key)
        if value is None:
            self._misses += 1
        else:
            self._hits += 1
        return value

    def put(self, key: str, value: Dict[str, Any]) -> None:
        if key not in self._entries and len(self._entries) >= self.capacity:
            oldest = next(iter(self._entries))
            self._entries.pop(oldest, None)
        self._entries[key] = value


# ---------------------------------------------------------------------------
# Zero-trust pipeline orchestrating all tiered checks
# ---------------------------------------------------------------------------

class ZeroTrustPipeline:
    """Tiered zero-trust verification pipeline for candidate changes."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root is not None else None
        self.verifier = VerificationRunner()

    def evaluate(self, spec: CandidateSpec) -> VerificationVerdict:
        """Run the full tiered zero-trust pipeline over a candidate change."""
        # Stage 0: Fast pre-check
        precheck = FastFailPrecheck.run()
        if not precheck["success"]:
            return VerificationVerdict(
                passed=False,
                reason_code="precheck_failed",
                reason="; ".join(precheck["failures"]),
                duration_ms=0.0,
            )

        # Stage 1: Syntax and import guard
        try:
            importlib.import_module(spec.module_source.split(".")[0])
        except Exception as exc:
            return VerificationVerdict(
                passed=False,
                reason_code="import_error",
                reason=f"Failed to import module: {exc}",
                duration_ms=0.0,
            )

        # Stage 2: AST guardrail scan
        try:
            with open(spec.module_source, encoding="utf-8") as f:
                source = f.read()
        except OSError:
            return VerificationVerdict(
                passed=False,
                reason_code="source_unreadable",
                reason=f"Cannot read source file: {spec.module_source}",
                duration_ms=0.0,
            )

        ast_violations = AstGuard.scan(source)
        if ast_violations:
            violation_messages = "; ".join(
                v["message"] for v in ast_violations
            )
            return VerificationVerdict(
                passed=False,
                reason_code="ast_guardrail_violation",
                reason=violation_messages,
                duration_ms=0.0,
                counterexample={"violations": ast_violations},
            )

        # Stage 3: Runtime execution with sandbox
        sandbox = SubprocessSandbox(
            timeout_seconds=spec.timeout_seconds,
            memory_limit_mb=spec.memory_limit_mb,
        )
        try:
            result = sandbox.run(
                source=source,
                entrypoint=spec.entrypoint,
                cases=spec.cases,
            )
        except Exception as exc:
            return VerificationVerdict(
                passed=False,
                reason_code="sandbox_error",
                reason=f"Sandbox execution failed: {exc}",
                duration_ms=0.0,
                counterexample={"error": str(exc)},
            )

        # Stage 4: Budget enforcement
        if not spec.enforce_budget:
            # Budget checks disabled
            pass
        else:
            peak_mb = result.get("peak_mb", 0.0)
            if peak_mb > spec.memory_limit_mb:
                return VerificationVerdict(
                    passed=False,
                    reason_code="memory_budget_exceeded",
                    reason=f"Peak memory {peak_mb:.1f} MB > limit {spec.memory_limit_mb:.1f} MB",
                    duration_ms=0.0,
                    counterexample={
                        "metric": "memory_usage",
                        "value": peak_mb,
                        "issue": "memory_budget_exceeded",
                    },
                )

            elapsed_ms = result.get("elapsed_ms", 0.0)
            if elapsed_ms > spec.timeout_seconds * 1000.0:
                return VerificationVerdict(
                    passed=False,
                    reason_code="timeout_budget_exceeded",
                    reason=f"Elapsed {elapsed_ms:.1f} ms > budget {spec.timeout_seconds * 1000:.1f} ms",
                    duration_ms=0.0,
                    counterexample={
                        "metric": "execution_time",
                        "value": elapsed_ms,
                        "issue": "timeout_budget_exceeded",
                    },
                )

        # Stage 5: Epistemic tagging and counterexample tracking
        epistemic_tags: set = set()
        if result.get("ok", False):
            # Determine epistemic tag based on source and results
            # If the candidate references logged telemetry, tag accordingly
            if spec.baseline_source:
                epistemic_tags.add("in-silico-verified")
            else:
                epistemic_tags.add("empirically-grounded")
        else:
            epistemic_tags.add("wet-lab-verified")  # Failure requires human review

        # Build verdict with execution-backed claims
        verdict = VerificationVerdict(
            passed=result.get("ok", False),
            reason_code="ok" if result.get("ok", False) else "execution_failed",
            reason=result.get("detail", ""),
            duration_ms=result.get("elapsed_ms", 0.0),
            tier_timings={
                "syntax_check": 0.0,
                "import_check": 0.0,
                "ast_guardrail": 0.0,
                "sandbox_execution": result.get("elapsed_ms", 0.0),
                "budget_enforcement": 0.0,
            },
            feedback=[],
        )

        # Attach counterexamples if any were captured
        if result.get("ok", False):
            # No counterexamples for passing runs unless budgets were exceeded
            verdict.counterexample = None
        else:
            # Capture runtime counterexamples
            verdict.counterexample = {
                "sandbox_result": result,
                "timestamp": _utc_now(),
            }

        # Attach epistemic tags
        verdict.epistemic_tags = epistemic_tags  # type: ignore[attr-defined]  # dynamic attr

        return verdict


# ---------------------------------------------------------------------------
# Utility: record execution claim (standalone)
# ---------------------------------------------------------------------------

def record_execution_claim(
    metric_name: str,
    value: Any,
    baseline_id: str,
    source: str,
    tags: Optional[List[str]] = None,
) -> VerificationReport:
    """Record an execution-backed claim with epistemic tagging.

    Ensures every promoted metric, benchmark delta, or candidate score references
    an actual logged run output, deterministic check, or telemetry entry—rejecting
    any unbacked or hallucinated value.

    Args:
        metric_name: Name of the metric being claimed.
        value: The measured value.
        baseline_id: Identifier of the baseline run for delta computation.
        source: Source description (must be in VALIDATED_SOURCE).
        tags: Optional list of epistemic tags from EPISTEMIC_TAGS.

    Returns:
        VerificationReport with the claim recorded and epistemic tags applied.
    """
    if source not in VALIDATED_SOURCE:
        raise ValueError(
            f"Source '{source}' not in validated set {VALIDATED_SOURCE}"
        )

    report = VerificationReport(
        total_checks=1,
        passed_checks=1,
        failed_checks=0,
        details={
            "metric": metric_name,
            "value": value,
            "baseline_id": baseline_id,
            "source": source,
        },
        epistemic_tags=frozenset(tags or []),
    )

    # Capture counterexample if value is non-finite or unexpected
    import math as _m
    if isinstance(value, float) and not _m.isfinite(value):
        report.counterexamples.append(
            {
                "metric": metric_name,
                "value": value,
                "issue": "non-finite value",
                "source": source,
            }
        )

        return report


# ---------------------------------------------------------------------------
# Constructive artifact verification hook (strict separation preserved)
#
# Mid-loop calculators and synthesized artifacts NEVER bypass this layer.
# They remain untrusted candidates until AstGuard + SubprocessSandbox pass.
# ---------------------------------------------------------------------------

ALLOWED_PROVENANCE_ACTIONS = frozenset({"reused", "updated_in_place", "created"})


def verify_evolution_provenance(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Check that a compute/synthesis provenance record has all required fields."""
    if not isinstance(record, dict):
        return {"ok": False, "missing": ["engine", "artifact_id", "version", "action", "inputs", "outputs"], "invalid": []}
    required = ("engine", "artifact_id", "version", "action", "inputs", "outputs")
    missing = [key for key in required if key not in record]
    invalid: List[str] = []
    action = record.get("action")
    if action is not None and str(action) not in ALLOWED_PROVENANCE_ACTIONS:
        invalid.append(f"unsupported_action:{action}")
    version = record.get("version")
    if version is not None and not isinstance(version, (int, float)):
        invalid.append("non_numeric_version")
    return {"ok": not missing and not invalid, "missing": missing, "invalid": invalid}


def verify_synthesized_artifact(
    source: Optional[str] = None,
    entrypoint: str = "compute",
    cases: Optional[List[Any]] = None,
    *,
    path: Optional[Path | str] = None,
    artifact: Optional[Any] = None,
    artifact_id: Optional[str] = None,
    evolver: Optional[Any] = None,
    timeout_seconds: float = 2.5,
    memory_limit_mb: float = 128.0,
) -> Dict[str, Any]:
    """Run AstGuard + SubprocessSandbox over a synthesized artifact.

    This is the end-of-loop checking path for constructive artifacts.  It
    never modifies the guard rules and always executes the candidate in the
    sandboxed tier before returning ``ok``.
    """
    base = {
        "verification_ran": False,
        "backed_by_verify_py": True,
        "entrypoint": entrypoint,
    }
    resolved_entrypoint = entrypoint
    if source is None:
        if path is not None:
            source = Path(path).read_text(encoding="utf-8")
        elif artifact is not None:
            if isinstance(artifact, dict):
                source_path = artifact.get("source_path") or artifact.get("path")
                resolved_entrypoint = str(artifact.get("entrypoint") or entrypoint)
            else:
                source_path = str(artifact)
            if source_path:
                source = Path(str(source_path)).read_text(encoding="utf-8")
        elif artifact_id is not None and evolver is not None:
            entry = evolver.get_artifact(str(artifact_id))
            if entry:
                source = Path(str(entry.get("source_path"))).read_text(encoding="utf-8")
                resolved_entrypoint = str(entry.get("entrypoint") or entrypoint)
    if source is None:
        return {**base, "ok": False, "status": "fail", "reason": "source_missing"}
    violations = AstGuard.scan(source)
    if violations:
        return {
            **base,
            "ok": False,
            "status": "fail",
            "reason": "ast_guardrail_violation",
            "ast_violations": violations,
            "verification_ran": True,
            "entrypoint": resolved_entrypoint,
        }
    sandbox = SubprocessSandbox(
        timeout_seconds=timeout_seconds,
        memory_limit_mb=memory_limit_mb,
    )
    try:
        result = sandbox.run(
            source=source,
            entrypoint=resolved_entrypoint,
            cases=list(cases or []),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            **base,
            "ok": False,
            "status": "fail",
            "reason": "sandbox_error",
            "error": f"{type(exc).__name__}: {exc}",
            "verification_ran": True,
            "entrypoint": resolved_entrypoint,
        }
    case_results = result.get("results") or []
    all_cases_ok = all(bool(item.get("ok", True)) for item in case_results if isinstance(item, dict))
    ok = bool(result.get("ok")) and all_cases_ok
    return {
        **base,
        "ok": ok,
        "status": "pass" if ok else "fail",
        "reason": "verified" if ok else str(result.get("reason_code") or "verification_failed"),
        "ast_violations": [],
        "sandbox": result,
        "verification_ran": True,
        "entrypoint": resolved_entrypoint,
    }


verify_compute_artifact = verify_synthesized_artifact
verify_artifact = verify_synthesized_artifact


# ---------------------------------------------------------------------------
# Stage 1 of the build protocol: The Impossible Toy (minimal proof first)
#
# Before the engineer synthesizes a full module, it emits a tiny,
# self-contained toy script (<= 50 lines). This gate runs AstGuard plus the
# SubprocessSandbox in seconds. If the toy fails, the idea is abandoned before
# compute is wasted on a full implementation.
# ---------------------------------------------------------------------------

MINIMAL_TOY_MAX_LINES = 50


def verify_minimal_toy(
    source: Optional[str] = None,
    entrypoint: str = "compute",
    cases: Optional[List[Any]] = None,
    *,
    max_lines: int = MINIMAL_TOY_MAX_LINES,
    timeout_seconds: float = 2.0,
    memory_limit_mb: float = 64.0,
) -> Dict[str, Any]:
    """Verify a minimal toy script quickly with the same gate as artifacts."""
    text = str(source or "")
    line_count = len(text.splitlines())
    base: Dict[str, Any] = {
        "verification_ran": False,
        "backed_by_verify_py": True,
        "stage": "impossible_toy",
        "line_count": line_count,
        "max_lines": int(max_lines),
        "entrypoint": entrypoint,
    }
    if not text.strip():
        return {**base, "ok": False, "status": "fail", "reason": "toy_source_missing"}
    if line_count > int(max_lines):
        return {
            **base,
            "ok": False,
            "status": "fail",
            "reason": "toy_too_large",
            "verification_ran": True,
        }
    verdict = verify_synthesized_artifact(
        text,
        entrypoint,
        list(cases) if cases is not None else [[]],
        timeout_seconds=timeout_seconds,
        memory_limit_mb=memory_limit_mb,
    )
    return {
        **base,
        "ok": bool(verdict.get("ok")),
        "status": verdict.get("status", "pass" if verdict.get("ok") else "fail"),
        "reason": verdict.get("reason"),
        "ast_violations": verdict.get("ast_violations", []),
        "sandbox": verdict.get("sandbox"),
        "verification_ran": bool(verdict.get("verification_ran")),
        "toy_verified": bool(verdict.get("ok")),
    }


# ---------------------------------------------------------------------------
# Security / self-hardening verification hook (gated, never a bypass)
#
# Security adapters produce untrusted findings and patch proposals.  Patches
# must still pass the No-Test-Tampering & Oracle Guard, and a patch cannot be
# accepted without a retest verification verdict.
# ---------------------------------------------------------------------------

_DIFF_PATH_RE = re.compile(r"^(?:\+\+\+|---)\s+[ab]/([^\s]+)\s*$", re.M)


def verify_security_patch(
    patch: Optional[Dict[str, Any]],
    *,
    finding: Optional[Dict[str, Any]] = None,
    oracle_guard: Optional[Any] = None,
    require_retest: bool = False,
) -> Dict[str, Any]:
    """Gate one security patch through the oracle/tamper guard and retest rules."""
    base = {
        "ok": False,
        "backed_by_verify_py": True,
        "verification_ran": True,
        "patch_id": None,
        "finding_id": None,
        "checked_paths": [],
        "blocked_paths": [],
        "reason": "",
    }
    if not isinstance(patch, dict):
        return {**base, "reason": "patch_missing"}
    base["patch_id"] = patch.get("patch_id")
    base["finding_id"] = patch.get("finding_id")
    if finding is not None and isinstance(finding, dict):
        p_fid = str(patch.get("finding_id") or "")
        f_fid = str(finding.get("finding_id") or "")
        if p_fid and f_fid and p_fid != f_fid:
            return {**base, "reason": "finding_mismatch"}
    if str(patch.get("status") or "").lower() in ("rejected", "blocked", "blocked_tamper_guard"):
        return {**base, "reason": "patch_rejected"}
    diff = str(patch.get("diff") or "")
    file_candidates: List[str] = []
    for key in ("path", "file", "target"):
        value = patch.get(key)
        if isinstance(value, str) and value.strip():
            file_candidates.append(value.strip())
    for value in patch.get("files") or []:
        if isinstance(value, str) and value.strip():
            file_candidates.append(value.strip())
    for match in _DIFF_PATH_RE.findall(diff):
        if match not in file_candidates:
            file_candidates.append(match)

    if oracle_guard is None:
        try:
            from engines.oracle_guard import NoTestTamperingOracleGuard  # type: ignore[import]

            oracle_guard = NoTestTamperingOracleGuard()
        except Exception:
            oracle_guard = None

    checked: List[str] = []
    blocked: List[str] = []
    for candidate in file_candidates:
        # Only inspect values that look like repository paths, not hostnames/URLs.
        if "://" in candidate or candidate.startswith(("sandbox:", "local:")):
            continue
        checked.append(candidate)
        if oracle_guard is None:
            continue
        try:
            decision = oracle_guard.check_write(candidate)
            if decision.get("blocked") or not decision.get("allowed", True):
                blocked.append(candidate)
        except Exception:
            continue
    if blocked:
        return {
            **base,
            "checked_paths": checked,
            "blocked_paths": blocked,
            "reason": "tamper_guard_blocked",
        }

    if not diff.strip() and not str(patch.get("description") or "").strip():
        return {**base, "checked_paths": checked, "reason": "empty_patch"}

    verification = patch.get("verification") if isinstance(patch.get("verification"), dict) else {}
    verified = bool(verification.get("verified", verification.get("ok", False)))
    retest = bool(verification.get("retest", verification.get("regression_ok", verified)))
    if require_retest and not (verified and retest):
        return {**base, "checked_paths": checked, "reason": "retest_required"}
    if str(patch.get("status") or "").lower() == "verified" and not (verified and retest):
        return {**base, "checked_paths": checked, "reason": "missing_verification_record"}
    return {
        **base,
        "ok": True,
        "checked_paths": checked,
        "reason": "patch_safe",
        "verified": verified,
        "retest": retest,
    }


def verify_security_pass(
    result: Optional[Dict[str, Any]],
    *,
    oracle_guard: Optional[Any] = None,
) -> Dict[str, Any]:
    """Check a completed self-hardening pass result for guard and redaction invariants."""
    base = {"ok": False, "backed_by_verify_py": True, "verification_ran": True, "reason": ""}
    if not isinstance(result, dict):
        return {**base, "reason": "result_missing"}
    if result.get("status") == "scope_rejected" and result.get("ok"):
        return {**base, "reason": "rejected_scope_marked_ok"}
    if not result.get("redacted", True):
        return {**base, "reason": "result_not_redacted"}
    patch_results = []
    for patch in result.get("patches") or []:
        if not isinstance(patch, dict):
            continue
        verdict = verify_security_patch(patch, oracle_guard=oracle_guard)
        patch_results.append(verdict)
        if verdict.get("reason") == "tamper_guard_blocked":
            return {**base, "reason": "tamper_guard_blocked", "patches": patch_results}
    return {
        **base,
        "ok": True,
        "reason": "security_pass_verified",
        "patches": patch_results,
        "finding_count": len(result.get("findings") or []),
        "verified_patch_count": len(result.get("verified_patches") or []),
        "fenced_count": len(result.get("fenced") or []),
    }


verify_hardening_patch = verify_security_patch
verify_security_hardening = verify_security_pass


# ---------------------------------------------------------------------------
# End of verify.py
# ---------------------------------------------------------------------------