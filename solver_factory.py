"""Gap-driven specialized solver factory for SASK v2.0-autonomy.

Detects uncovered ``(domain, variant)`` pairs against the unified
``solver_registry``, logs gaps atomically to ``state/solver_gaps.json`` (deduped
and capped), synthesizes narrow deterministic modules under ``solvers/custom/``,
and gates registration on positive checks, counterexamples, and cross-checks.

Synthesis is strictly symbolic and exact (rational arithmetic); no training,
no network, and no holdout access. Holdout suite files are refused as inputs or
outputs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json, atomic_write_text
import solver_registry

ROOT = Path(__file__).resolve().parent
GAPS_RELATIVE = Path("state") / "solver_gaps.json"
CUSTOM_DIR_RELATIVE = Path("solvers") / "custom"
HOLDOUT_BASENAMES = frozenset(
    {
        "verify_holdout_suite.json",
        "verify_golden_suite.json",
        "verify_integrity.json",
    }
)
MAX_GAPS = 120
SYNTHESIZABLE_PAIRS = frozenset(
    {
        ("logic", "smt_lia"),
        ("arithmetic", "exact_fraction"),
        ("rationals", "exact_fraction"),
        ("algebra", "linear_q"),
    }
)
# Offline pip package that enables a declared module backend.
BACKEND_PACKAGE_HINTS: Dict[str, str] = {
    "z3-solver": "z3-solver",
    "sympy": "sympy",
    "python-sat": "python-sat",
    "ortools": "ortools",
    "pint": "pint",
}
BACKEND_TOOLCHAIN_HINTS: Dict[str, str] = {
    "lean4": "lean",
    "coq": "coqc",
    "isabelle": "isabelle",
}
DIAGNOSTIC_FIELDS: Tuple[str, ...] = (
    "backend",
    "root_cause",
    "remediation",
    "actionable",
    "maturity_tier",
    "deferred",
    "defer_reason",
)
ESCALATION_COUNTER_KEY = "requires_sat_cp_sat_over_z3"
DEFERRED_PACKAGES: Tuple[str, ...] = ("python-sat", "ortools")


def classify_gap(
    domain: str,
    variant: str,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Explain why ``(domain, variant)`` is uncovered and how to fix it."""
    snap = dict(registry_snapshot or solver_registry.snapshot())
    if not isinstance(snap.get("backends"), list):
        # Minimal snapshots (coverage only) keep the legacy synthesizable path.
        return {
            "backend": None,
            "root_cause": "uncovered_pair",
            "remediation": "re-run registry coverage after backend availability changes",
            "actionable": True,
            "maturity_tier": None,
        }
    candidates = [
        entry
        for entry in snap.get("backends") or []
        if domain in (entry.get("domain") or []) and variant in (entry.get("variant") or [])
    ]
    if not candidates:
        return {
            "backend": None,
            "root_cause": "no_declared_backend",
            "remediation": "declare a backend for this domain/variant or drop it from required coverage",
            "actionable": False,
            "maturity_tier": None,
        }
    # Prefer gate-eligible backends when several declare the pair.
    candidates.sort(key=lambda entry: (not bool(entry.get("gate_eligible", True)), str(entry.get("name"))))
    entry = candidates[0]
    name = str(entry.get("name") or "unknown")
    tier = str(entry.get("maturity_tier") or "stable")
    gate_eligible = bool(entry.get("gate_eligible", True))
    env_flag = entry.get("env_flag")
    flag_value = str(entry.get("flag_value") or os.environ.get(str(env_flag or ""), "0")).strip().lower()
    if not gate_eligible:
        return {
            "backend": name,
            "root_cause": "quarantined_non_gate_eligible_backend",
            "remediation": "none: quarantined adapter is excluded from coverage and promotion gates by design",
            "actionable": False,
            "maturity_tier": tier,
        }
    if env_flag and flag_value not in ("1", "true", "yes", "on"):
        return {
            "backend": name,
            "root_cause": f"flag_disabled:{env_flag}",
            "remediation": f"set {env_flag}=1 and install the backend toolchain",
            "actionable": True,
            "maturity_tier": tier,
        }
    probe = entry.get("probe") if isinstance(entry.get("probe"), Mapping) else {}
    probe_kind = str(probe.get("kind") or "")
    if not entry.get("available"):
        if name in BACKEND_PACKAGE_HINTS:
            pkg = BACKEND_PACKAGE_HINTS[name]
            return {
                "backend": name,
                "root_cause": f"optional_package_missing:{pkg}",
                "remediation": f"pip install {pkg}",
                "actionable": True,
                "maturity_tier": tier,
            }
        if name in BACKEND_TOOLCHAIN_HINTS:
            tool = BACKEND_TOOLCHAIN_HINTS[name]
            return {
                "backend": name,
                "root_cause": f"external_toolchain_missing:{tool}",
                "remediation": f"install {tool} (not auto-installed)",
                "actionable": True,
                "maturity_tier": tier,
            }
        if probe_kind == "module" and probe.get("value") in BACKEND_PACKAGE_HINTS:
            pkg = BACKEND_PACKAGE_HINTS[str(probe.get("value"))]
            return {
                "backend": name,
                "root_cause": f"optional_package_missing:{pkg}",
                "remediation": f"pip install {pkg}",
                "actionable": True,
                "maturity_tier": tier,
            }
        if probe_kind in ("binary", "module_or_binary"):
            return {
                "backend": name,
                "root_cause": "external_toolchain_missing",
                "remediation": f"install the external toolchain for {name} (not auto-installed)",
                "actionable": True,
                "maturity_tier": tier,
            }
        return {
            "backend": name,
            "root_cause": "backend_unavailable",
            "remediation": f"make backend {name} available",
            "actionable": True,
            "maturity_tier": tier,
        }
    return {
        "backend": name,
        "root_cause": "uncovered_pair",
        "remediation": "re-run registry coverage after backend availability changes",
        "actionable": True,
        "maturity_tier": tier,
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _assert_not_protected(path: Path) -> None:
    if Path(path).name.lower() in HOLDOUT_BASENAMES:
        raise PermissionError(f"refusing to touch protected suite file: {Path(path).name}")


def _load_gaps(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict) and isinstance(payload.get("gaps"), list):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {"version": 1, "capped": MAX_GAPS, "gaps": [], "updated_at": None}


def load_gaps(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else ROOT
    return _load_gaps(root / GAPS_RELATIVE)


def record_gaps(
    gaps: Sequence[Mapping[str, Any]],
    *,
    repo_root: Optional[Path | str] = None,
    cap: int = MAX_GAPS,
    dry_run: bool = False,
    escalation_increment: int = 0,
) -> Dict[str, Any]:
    """Dedupe gaps by ``domain|variant|reason`` and persist atomically."""
    root = Path(repo_root) if repo_root is not None else ROOT
    path = root / GAPS_RELATIVE
    _assert_not_protected(path)
    payload = _load_gaps(path)
    counters = payload.get("escalation_counters")
    counters = dict(counters) if isinstance(counters, Mapping) else {}
    counters[ESCALATION_COUNTER_KEY] = int(counters.get(ESCALATION_COUNTER_KEY, 0) or 0) + max(
        0, int(escalation_increment)
    )
    existing: Dict[str, Dict[str, Any]] = {}
    for item in payload.get("gaps", []):
        if not isinstance(item, Mapping):
            continue
        domain = str(item.get("domain") or "unknown")
        variant = str(item.get("variant") or "unknown")
        key = f"{domain}|{variant}"
        if key in existing:
            existing[key]["detections"] = int(existing[key].get("detections", 1)) + int(
                item.get("detections", 1)
            )
            continue
        entry = dict(item)
        entry["key"] = key
        entry["domain"] = domain
        entry["variant"] = variant
        existing[key] = entry
    added = 0
    for raw in gaps:
        domain = str(raw.get("domain") or "unknown")
        variant = str(raw.get("variant") or "unknown")
        reason = str(raw.get("reason") or "uncovered")
        key = f"{domain}|{variant}"
        stamp = _utc_now()
        diagnostics = {
            field: raw[field] for field in DIAGNOSTIC_FIELDS if field in raw
        }
        if key in existing:
            existing[key]["detections"] = int(existing[key].get("detections", 1)) + 1
            existing[key]["last_seen"] = stamp
            existing[key]["reason"] = reason
            existing[key].update(diagnostics)
            if raw.get("synthesized"):
                existing[key]["synthesized"] = True
        else:
            entry = {
                "key": key,
                "domain": domain,
                "variant": variant,
                "reason": reason,
                "detections": 1,
                "first_seen": stamp,
                "last_seen": stamp,
                "synthesized": bool(raw.get("synthesized", False)),
            }
            entry.update(diagnostics)
            existing[key] = entry
            added += 1
    ordered = sorted(
        existing.values(),
        key=lambda item: (-int(item.get("detections", 0)), str(item.get("key"))),
    )[: max(1, int(cap))]
    result = {
        "version": 1,
        "capped": max(1, int(cap)),
        "gaps": ordered,
        "total_detected": len(ordered),
        "escalation_counters": counters,
        "updated_at": _utc_now(),
    }
    if not dry_run:
        atomic_write_json(path, result, indent=2, sort_keys=True)
    return {
        "added": added,
        "total": len(ordered),
        "payload": result,
        "escalation_counters": counters,
    }


def detect_gaps(
    *,
    repo_root: Optional[Path | str] = None,
    synthesize: bool = True,
    cap: int = MAX_GAPS,
    dry_run: bool = False,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Find uncovered required pairs, log them, and optionally synthesize modules."""
    snap = dict(registry_snapshot or solver_registry.snapshot())
    covered = {tuple(pair) for pair in snap.get("domain_variant_coverage", {}).get("covered", [])}
    required = [tuple(pair) for pair in snap.get("domain_variant_coverage", {}).get("required", [])]
    gaps = []
    for domain, variant in required:
        if (domain, variant) in covered:
            continue
        diagnostic = classify_gap(domain, variant, snap)
        gap = {
            "domain": domain,
            "variant": variant,
            "reason": diagnostic["root_cause"],
            **diagnostic,
        }
        reason = str(gap.get("reason") or "")
        if any(reason == f"optional_package_missing:{pkg}" for pkg in DEFERRED_PACKAGES):
            gap["deferred"] = True
            gap["defer_reason"] = "demand_driven_optional_install"
        gaps.append(gap)
    z3_entry = next(
        (e for e in (snap.get("backends") or []) if e.get("name") == "z3-solver"),
        None,
    )
    z3_available = bool(z3_entry and z3_entry.get("available"))
    sat_cp_sat_demand = sum(
        1
        for gap in gaps
        if any(
            str(gap.get("reason") or "") == f"optional_package_missing:{pkg}"
            for pkg in DEFERRED_PACKAGES
        )
    )
    escalation_increment = sat_cp_sat_demand if z3_available else 0
    synthesized: List[Dict[str, Any]] = []
    if gaps and synthesize:
        for gap in gaps:
            pair = (str(gap["domain"]), str(gap["variant"]))
            if not gap.get("actionable", True):
                gap["synthesized"] = False
                continue
            if pair not in SYNTHESIZABLE_PAIRS:
                gap["synthesized"] = False
                if str(gap.get("reason") or "").startswith("optional_package_missing") or gap.get("reason") in (
                    "external_toolchain_missing",
                    "flag_disabled",
                ) or str(gap.get("reason") or "").startswith("flag_disabled"):
                    # Keep the precise root cause; do not mask it as unsynthesizable.
                    pass
                else:
                    gap["reason"] = "uncovered_pair_not_symbolically_synthesizable"
                continue
            outcome = synthesize_for_gap(gap["domain"], gap["variant"], repo_root=repo_root, dry_run=dry_run)
            gap["synthesized"] = bool(outcome.get("registered"))
            if outcome.get("registered"):
                synthesized.append(outcome)
    logged = record_gaps(
        gaps,
        repo_root=repo_root,
        cap=cap,
        dry_run=dry_run,
        escalation_increment=escalation_increment,
    )
    counters = dict(logged.get("escalation_counters") or {})
    return {
        "gaps_detected": len(gaps),
        "gaps_added": logged["added"],
        "gaps_total": logged["total"],
        "escalation_counters": counters,
        ESCALATION_COUNTER_KEY: int(counters.get(ESCALATION_COUNTER_KEY, 0) or 0),
        "z3_available": z3_available,
        "deferred_optional_packages": list(DEFERRED_PACKAGES),
        "synthesized": synthesized,
        "registered_count": len(synthesized),
        "dry_run": dry_run,
    }


def _module_source(domain: str, variant: str, name: str) -> str:
    safe_domain = domain.replace('"', "")
    safe_variant = variant.replace('"', "")
    return f'''"""Auto-generated narrow exact solver ({safe_domain}/{safe_variant}).

Generated by solver_factory.py. Handles quantifier-free linear equations over
exact rationals. Not audited for use outside this narrow fragment.
"""

from __future__ import annotations

from fractions import Fraction

SOLVER_METADATA = {{
    "name": "{name}",
    "domain": ["{safe_domain}"],
    "variant": ["{safe_variant}"],
    "language_or_solver": "Python stdlib fractions (solver_factory)",
    "logic_system": "quantifier-free linear equalities over Q",
    "axioms": ["classical_logic", "field_axioms_Q"],
    "domain_assumptions": ["single linear variable", "exact rational coefficients"],
    "trusted_base": "solver_factory synthesized module (unaudited, exact arithmetic)",
    "maturity_tier": "research_preview",
    "outcome": [
        "proved",
        "disproved_with_counterexample",
        "unknown_undecidable",
        "out_of_fragment",
    ],
}}


def _as_fraction(value):
    if isinstance(value, bool):
        raise ValueError("bool is not a number")
    if isinstance(value, (int, str)):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    raise ValueError("unsupported numeric type")


def solve(payload):
    """Solve a*x + b == 0 for x over Q, or detect contradiction/identity."""
    if not isinstance(payload, dict):
        return {{"outcome": "out_of_fragment", "reason": "payload_not_mapping"}}
    try:
        a = _as_fraction(payload.get("a", 0))
        b = _as_fraction(payload.get("b", 0))
    except (ValueError, ZeroDivisionError) as exc:
        return {{"outcome": "out_of_fragment", "reason": str(exc)}}
    if a == 0:
        if b == 0:
            return {{"outcome": "unknown_undecidable", "reason": "identity_no_unique_witness"}}
        return {{
            "outcome": "disproved_with_counterexample",
            "counterexample": {{"a": str(a), "b": str(b)}},
            "reason": "contradiction_zero_slope",
        }}
    witness = -b / a
    return {{"outcome": "proved", "witness": {{"x": str(witness)}}, "reason": "unique_rational_root"}}


def check_witness(payload, witness):
    """Independently substitute a witness back into a*x + b == 0."""
    try:
        a = _as_fraction(payload.get("a", 0))
        b = _as_fraction(payload.get("b", 0))
        x = _as_fraction((witness or {{}}).get("x"))
    except (ValueError, ZeroDivisionError):
        return False
    return a * x + b == 0
'''


def _gate_module(
    module_path: Path,
    *,
    check_runner: Optional[Callable[[Path], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Gate registration on positive checks, counterexamples, and cross-checks."""
    checks = {"positive": False, "counterexample": False, "cross_check": False}
    if check_runner is not None:
        try:
            result = dict(check_runner(module_path) or {})
        except Exception as exc:  # pragma: no cover - defensive
            return {"passed": False, "checks": checks, "reason": f"runner_error:{exc}"}
        for key in checks:
            checks[key] = bool(result.get(key))
        return {"passed": all(checks.values()), "checks": checks, "reason": result.get("reason")}
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"sask_custom_{module_path.stem}", module_path)
    if spec is None or spec.loader is None:
        return {"passed": False, "checks": checks, "reason": "import_spec_failed"}
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        return {"passed": False, "checks": checks, "reason": f"import_error:{exc}"}
    solve = getattr(module, "solve", None)
    check_witness = getattr(module, "check_witness", None)
    if not callable(solve) or not callable(check_witness):
        return {"passed": False, "checks": checks, "reason": "missing_entrypoints"}

    # Positive check: 2x + 3 == 7 must prove a witness.
    positive_payload = {"a": 2, "b": -4}
    positive = solve(positive_payload)
    if positive.get("outcome") == "proved" and check_witness(
        positive_payload, positive.get("witness")
    ):
        checks["positive"] = True

    # Counterexample check: 0x + 1 == 0 must be refuted with a counterexample.
    contradiction = solve({"a": 0, "b": 1})
    if (
        contradiction.get("outcome") == "disproved_with_counterexample"
        and contradiction.get("counterexample")
    ):
        checks["counterexample"] = True

    # Cross-check: independent exact substitution must agree.
    cross_payload = {"a": "3/2", "b": "-3"}
    cross = solve(cross_payload)
    if cross.get("outcome") == "proved" and check_witness(cross_payload, cross.get("witness")):
        from fractions import Fraction

        witness_x = Fraction(str((cross.get("witness") or {}).get("x")))
        if Fraction(3, 2) * witness_x - 3 == 0:
            checks["cross_check"] = True

    return {"passed": all(checks.values()), "checks": checks, "reason": "ok" if all(checks.values()) else "gate_failed"}


def synthesize_for_gap(
    domain: str,
    variant: str,
    *,
    repo_root: Optional[Path | str] = None,
    dry_run: bool = False,
    check_runner: Optional[Callable[[Path], Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Synthesize, verify, and register a narrow module for one gap."""
    root = Path(repo_root) if repo_root is not None else ROOT
    digest = hashlib.sha256(f"{domain}|{variant}".encode("utf-8")).hexdigest()[:12]
    name = f"custom_{domain}_{variant}_{digest}"
    custom_dir = root / CUSTOM_DIR_RELATIVE
    module_path = custom_dir / f"{name}.py"
    _assert_not_protected(module_path)
    if dry_run:
        source = _module_source(domain, variant, name)
        return {
            "registered": False,
            "dry_run": True,
            "name": name,
            "path": module_path.relative_to(root).as_posix(),
            "source_bytes": len(source.encode("utf-8")),
        }
    # Ensure package markers exist (additive only).
    solvers_init = root / "solvers" / "__init__.py"
    custom_init = custom_dir / "__init__.py"
    if not solvers_init.exists():
        atomic_write_text(solvers_init, '"""Generated and built-in solver packages."""\n')
    if not custom_init.exists():
        atomic_write_text(custom_init, '"""Synthesized narrow solver modules."""\n')
    source = _module_source(domain, variant, name)
    atomic_write_text(module_path, source)
    gate = _gate_module(module_path, check_runner=check_runner)
    registered = False
    if gate["passed"]:
        import importlib.util

        spec = importlib.util.spec_from_file_location(name, module_path)
        metadata: Dict[str, Any] = {}
        if spec is not None and spec.loader is not None:
            module = importlib.util.module_from_spec(spec)
            try:
                spec.loader.exec_module(module)
                metadata = dict(getattr(module, "SOLVER_METADATA", {}) or {})
            except Exception:
                metadata = {}
        if metadata:
            metadata["name"] = name
            metadata["gate_checks"] = gate["checks"]
            metadata["generated_at"] = _utc_now()
            ok, problems = solver_registry.register_custom_backend(metadata)
            registered = bool(ok)
            gate["metadata_problems"] = problems
    return {
        "registered": registered,
        "name": name,
        "path": module_path.relative_to(root).as_posix(),
        "gate": gate,
    }


def reconcile_gaps(
    repo_root: Optional[Path | str] = None,
    *,
    dry_run: bool = False,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Mark optional-package gaps resolved after a demand-triggered install.

    Existing gap entries are kept in place for audit history and tagged
    ``resolved`` with ``resolved_reason``; no file is deleted and no counter is
    silently zeroed. Returns the still-pending deferred gap count.
    """
    root = Path(repo_root) if repo_root is not None else ROOT
    path = root / GAPS_RELATIVE
    payload = _load_gaps(path)
    snap = dict(registry_snapshot or solver_registry.snapshot())
    by_name = {
        str(entry.get("name")): entry
        for entry in (snap.get("backends") or [])
        if isinstance(entry, Mapping)
    }
    now = _utc_now()
    changed = 0
    resolved: List[str] = []
    pending = 0
    for gap in payload.get("gaps") or []:
        if not isinstance(gap, dict):
            continue
        backend = str(gap.get("backend") or "")
        entry = by_name.get(backend)
        reason = str(gap.get("reason") or "")
        optional = any(reason == f"optional_package_missing:{pkg}" for pkg in DEFERRED_PACKAGES)
        if optional and entry is not None and entry.get("available"):
            if not gap.get("resolved"):
                gap["resolved"] = True
                gap["resolved_at"] = now
                gap["resolved_reason"] = "demand_triggered_optional_install"
                changed += 1
            gap["deferred"] = False
            key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
            if key not in resolved:
                resolved.append(key)
        elif optional and gap.get("deferred") and not gap.get("resolved"):
            pending += 1
    installs = dict(payload.get("demand_triggered_installs") or {})
    try:
        import importlib.metadata
    except Exception:  # pragma: no cover - stdlib always present
        importlib = None  # type: ignore[assignment]
        importlib.metadata = None  # type: ignore[assignment]
    for pkg in DEFERRED_PACKAGES:
        backend_name = None
        for name, hint in BACKEND_PACKAGE_HINTS.items():
            if hint == pkg:
                backend_name = name
                break
        entry = by_name.get(backend_name or "")
        if entry is not None and entry.get("available"):
            version = None
            try:
                version = importlib.metadata.version(pkg)
            except Exception:
                version = None
            installs[pkg] = {
                "installed": version,
                "backend": backend_name,
                "recorded_at": now,
            }
    counters = dict(payload.get("escalation_counters") or {})
    resolved_flag = pending == 0 and bool(resolved)
    payload["demand_triggered_installs"] = installs
    payload["escalation_resolved"] = {
        ESCALATION_COUNTER_KEY: {
            "resolved": resolved_flag,
            "pending_gaps": pending,
            "resolved_gaps": resolved,
            "recorded_at": now,
        }
    }
    payload["updated_at"] = now
    if not dry_run:
        atomic_write_json(path, payload, indent=2, sort_keys=True)
    return {
        "changed": changed,
        "resolved_gaps": resolved,
        "pending_deferred_gaps": pending,
        "resolved": resolved_flag,
        "demand_triggered_installs": installs,
        "escalation_counters": counters,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK solver gap factory")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--no-synthesize", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = detect_gaps(
        repo_root=args.repo_root,
        synthesize=not args.no_synthesize,
        dry_run=args.dry_run,
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
