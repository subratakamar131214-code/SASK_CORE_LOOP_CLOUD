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
) -> Dict[str, Any]:
    """Dedupe gaps by ``domain|variant|reason`` and persist atomically."""
    root = Path(repo_root) if repo_root is not None else ROOT
    path = root / GAPS_RELATIVE
    _assert_not_protected(path)
    payload = _load_gaps(path)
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
        if key in existing:
            existing[key]["detections"] = int(existing[key].get("detections", 1)) + 1
            existing[key]["last_seen"] = stamp
            existing[key]["reason"] = reason
            if raw.get("synthesized"):
                existing[key]["synthesized"] = True
        else:
            existing[key] = {
                "key": key,
                "domain": domain,
                "variant": variant,
                "reason": reason,
                "detections": 1,
                "first_seen": stamp,
                "last_seen": stamp,
                "synthesized": bool(raw.get("synthesized", False)),
            }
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
        "updated_at": _utc_now(),
    }
    if not dry_run:
        atomic_write_json(path, result, indent=2, sort_keys=True)
    return {"added": added, "total": len(ordered), "payload": result}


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
    gaps = [
        {"domain": domain, "variant": variant, "reason": "uncovered_pair"}
        for domain, variant in required
        if (domain, variant) not in covered
    ]
    synthesized: List[Dict[str, Any]] = []
    if gaps and synthesize:
        for gap in gaps:
            pair = (str(gap["domain"]), str(gap["variant"]))
            if pair not in SYNTHESIZABLE_PAIRS:
                gap["synthesized"] = False
                gap["reason"] = "uncovered_pair_not_symbolically_synthesizable"
                continue
            outcome = synthesize_for_gap(gap["domain"], gap["variant"], repo_root=repo_root, dry_run=dry_run)
            gap["synthesized"] = bool(outcome.get("registered"))
            if outcome.get("registered"):
                synthesized.append(outcome)
    logged = record_gaps(gaps, repo_root=repo_root, cap=cap, dry_run=dry_run)
    return {
        "gaps_detected": len(gaps),
        "gaps_added": logged["added"],
        "gaps_total": logged["total"],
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
