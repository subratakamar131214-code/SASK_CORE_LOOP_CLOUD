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
import ast
import hashlib
import json
import os
import re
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
TRANSLATION_FORMALISMS: Tuple[str, ...] = (
    "sympy",
    "egraph_engine",
    "z3-solver",
    "python-sat",
    "ortools",
    "micro_solver",
)
_FORMALISM_BACKENDS: Dict[str, str] = {
    "sympy": "sympy",
    "egraph_engine": "egraph_engine",
    "z3-solver": "z3-solver",
    "python-sat": "python-sat",
    "ortools": "ortools",
    "micro_solver": "micro_solver",
}
NON_DUAL_BRIDGE_FORMALISMS: Tuple[str, ...] = TRANSLATION_FORMALISMS


def _canonical_constraint_text(text: Any) -> str:
    """Deterministic canonical form used as an equivalence-class key."""
    raw = re.sub(r"\s+", " ", str(text or "").strip())
    raw = raw.replace("==", "=").replace("&&", " and ").replace("||", " or ")
    raw = re.sub(r"(?<![=!<>])!(?!=)", " not ", raw)
    raw = re.sub(r"\s*([=!<>+\-*/^(),])\s*", r"\1", raw)
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw
_NONLINEAR_TOKEN = re.compile(
    r"(\*\*|\^|\bsin\s*\(|\bcos\s*\(|\btan\s*\(|\bexp\s*\(|\blog\s*\(|\bforall\b|\bexists\b|\bintegral\b|\blimit\b)",
    re.IGNORECASE,
)
_ARITHMETIC_TOKEN = re.compile(r"(<=|>=|<|>|\+|-|\*|\^|/|\bforall\b|\bexists\b)")
_DIVISION_TOKEN = re.compile(r"(//|/)")
_QUANTIFIER_TOKEN = re.compile(r"\b(forall|exists)\b", re.IGNORECASE)


def _translate_constraint_text(text: str, target: str) -> Tuple[Optional[str], Optional[str]]:
    """Deterministically rewrite one constraint; return (text, drop_reason)."""
    raw = " ".join(str(text or "").split())
    if not raw:
        return "", None
    lowered = raw.lower()
    if target == "python-sat":
        if _ARITHMETIC_TOKEN.search(raw) or _NONLINEAR_TOKEN.search(raw):
            return None, "arithmetic_not_cnf"
        out = raw.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
        out = re.sub(r"\bnot\s+not\b", "", out, flags=re.IGNORECASE)
        return out, None
    if target == "ortools":
        if _NONLINEAR_TOKEN.search(raw) or re.search(r"/", raw):
            return None, "nonlinear_or_rational_not_linear_integer"
        if _QUANTIFIER_TOKEN.search(raw):
            return None, "quantifier_not_linear_integer"
        out = raw.replace("&&", " and ").replace("||", " or ").replace("^", "**")
        return out, None
    if target == "micro_solver":
        if re.search(r"\b(sin|cos|tan|exp|log)\s*\(", lowered) or _QUANTIFIER_TOKEN.search(raw):
            return None, "out_of_bounded_fragment"
        out = raw.replace("&&", " and ").replace("||", " or ").replace("^", "**")
        return out, None
    if target == "egraph_engine":
        if _QUANTIFIER_TOKEN.search(raw) or re.search(r"\b(integral|limit|sin|cos|exp|log)\s*\(", lowered):
            return None, "out_of_rewrite_fragment"
        out = raw.replace("==", "=").replace("&&", " and ").replace("||", " or ").replace("^", "**")
        return out, None
    if target in ("sympy", "z3-solver"):
        out = raw.replace("&&", " and ").replace("||", " or ").replace("^", "**")
        out = re.sub(r"(?<![=!<>])=(?!=)", "==", out)
        return out, None
    return None, f"unknown_target_formalism:{target}"


def translate_obligation(
    obligation: Mapping[str, Any],
    source_formalism: str,
    target_formalism: str,
    *,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic cross-math/cross-domain translation with explicit vetoes."""
    data = dict(obligation or {})
    source = str(source_formalism or "").strip().lower()
    target = str(target_formalism or "").strip().lower()
    raw_constraints = data.get("constraints")
    if raw_constraints is None:
        raw_constraints = []
        if data.get("lhs") is not None or data.get("rhs") is not None:
            raw_constraints = [f"{data.get('lhs', '')} == {data.get('rhs', '')}"]
    elif isinstance(raw_constraints, str):
        raw_constraints = [raw_constraints]
    else:
        raw_constraints = [str(c) for c in raw_constraints]
    translated: List[str] = []
    dropped: List[str] = []
    drop_reasons: Dict[str, str] = {}
    for constraint in raw_constraints:
        out, reason = _translate_constraint_text(constraint, target)
        if reason is not None or out is None:
            dropped.append(constraint)
            drop_reasons[constraint] = str(reason or "unrepresentable")
        else:
            translated.append(out)
    semantic_trap = bool(data.get("translation_semantic_mismatch") is True)
    if _DIVISION_TOKEN.search(" ".join(raw_constraints)) and target in ("python-sat", "ortools"):
        semantic_trap = True
    spec_drift = bool(data.get("spec_drift") is True)
    mismatch = bool(semantic_trap or dropped)
    retention_ok = bool(not dropped and data.get("constraint_retention_ok") is not False)
    unit_signature = str(data.get("unit_signature") or "dimensionless")
    backend = _FORMALISM_BACKENDS.get(target)
    available_names = []
    if isinstance(registry_snapshot, Mapping) and registry_snapshot.get("available"):
        available_names = [str(x) for x in registry_snapshot.get("available") or []]
    if available_names:
        target_available = bool(backend in available_names or target == "micro_solver")
        formalism_availability = {
            name: bool(_FORMALISM_BACKENDS[name] in available_names or name == "micro_solver")
            for name in TRANSLATION_FORMALISMS
        }
    else:
        try:
            target_available = bool(solver_registry.runtime_probe(backend or target))
            formalism_availability = {
                name: bool(solver_registry.runtime_probe(_FORMALISM_BACKENDS[name]))
                for name in TRANSLATION_FORMALISMS
            }
        except Exception:
            target_available = False
            formalism_availability = {name: False for name in TRANSLATION_FORMALISMS}
    vetoes: List[str] = []
    if dropped:
        vetoes.append("dropped_constraints")
    if mismatch:
        vetoes.append("translation_semantic_mismatch")
    if spec_drift:
        vetoes.append("spec_drift")
    if not retention_ok and "dropped_constraints" not in vetoes:
        vetoes.append("dropped_constraints")
    boundary_status = "vetoed" if vetoes else (
        "bounded_translated" if target_available else "target_backend_unavailable"
    )
    ceiling_reason = None
    if vetoes:
        ceiling_reason = vetoes[0]
    elif not target_available:
        ceiling_reason = "missing_backend"
    return {
        "ok": not vetoes,
        "source_formalism": source,
        "target_formalism": target,
        "formalisms_supported": list(TRANSLATION_FORMALISMS),
        "target_backend": target,
        "target_backend_available": bool(target_available),
        "formalism_availability": formalism_availability,
        "constraints": list(raw_constraints),
        "translated_constraints": translated,
        "dropped_constraints": dropped,
        "drop_reasons": drop_reasons,
        "constraint_retention_ok": retention_ok,
        "unit_signature": unit_signature,
        "spec_drift": spec_drift,
        "translation_semantic_mismatch": mismatch,
        "vetoes": vetoes,
        "boundary_status": boundary_status,
        "ceiling_reason": ceiling_reason,
        "physical_validation_required": bool(data.get("physical_validation_required", False)),
        "verified": False,
    }


def non_dual_bridge(
    obligation: Mapping[str, Any],
    *,
    source_formalism: Optional[str] = None,
    target_formalism: Optional[str] = None,
    registry_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Non-dual engineering bridge across compatible solver formalisms.

    Unifies constraints into deterministic equivalence/quotient classes while
    keeping distinct source/target formalism provenance, unit signatures, spec
    drift, and translation-semantic mismatch vetoes. It never claims proof.
    """
    data = dict(obligation or {})
    source = str(
        source_formalism or data.get("source_formalism") or "sympy"
    ).strip().lower()
    target = str(
        target_formalism or data.get("target_formalism") or source
    ).strip().lower()
    raw_constraints = data.get("constraints")
    if raw_constraints is None:
        raw_constraints = []
        if data.get("lhs") is not None or data.get("rhs") is not None:
            raw_constraints = [f"{data.get('lhs', '')} == {data.get('rhs', '')}"]
    elif isinstance(raw_constraints, str):
        raw_constraints = [raw_constraints]
    else:
        raw_constraints = [str(c) for c in raw_constraints]
    unit_signature = str(data.get("unit_signature") or "dimensionless")
    spec_drift = bool(data.get("spec_drift") is True)
    fallback_snapshot = registry_snapshot
    if fallback_snapshot is None:
        try:
            fallback_snapshot = {"available": solver_registry.available_backends()}
        except Exception:
            fallback_snapshot = {"available": []}
    classes: Dict[str, Dict[str, Any]] = {}
    compatible_formalisms: List[str] = []
    formalism_availability: Dict[str, bool] = {}
    dropped: List[str] = []
    drop_reasons: Dict[str, str] = {}
    target_ok = True
    incompatible_formalisms: List[Dict[str, Any]] = []
    for formalism in NON_DUAL_BRIDGE_FORMALISMS:
        translated_ok = True
        formalism_members: List[Dict[str, Any]] = []
        formalism_dropped: List[str] = []
        formalism_reasons: Dict[str, str] = {}
        for constraint in raw_constraints:
            translation = translate_obligation(
                {
                    "constraints": [constraint],
                    "unit_signature": unit_signature,
                    "spec_drift": spec_drift,
                    "physical_validation_required": bool(
                        data.get("physical_validation_required", False)
                    ),
                },
                source,
                formalism,
                registry_snapshot=fallback_snapshot,
            )
            formalism_availability[formalism] = bool(
                translation.get("target_backend_available", False)
            )
            retained = bool(
                translation.get("constraint_retention_ok", False)
                and not translation.get("translation_semantic_mismatch", False)
            )
            if not retained:
                translated_ok = False
                reason = str(
                    (translation.get("drop_reasons") or {}).get(constraint)
                    or translation.get("ceiling_reason")
                    or "dropped_constraints"
                )
                formalism_dropped.append(constraint)
                formalism_reasons[constraint] = reason
                formalism_members.append(
                    {
                        "formalism": formalism,
                        "source_formalism": source,
                        "target_formalism": formalism,
                        "constraint": constraint,
                        "retained": False,
                        "drop_reason": reason,
                    }
                )
                continue
            translated_text = str((translation.get("translated_constraints") or [""])[0] or constraint)
            canonical = _canonical_constraint_text(translated_text)
            entry = classes.setdefault(
                canonical,
                {
                    "canonical": canonical,
                    "quotient_representative": canonical,
                    "members": [],
                },
            )
            member = {
                "formalism": formalism,
                "source_formalism": source,
                "target_formalism": formalism,
                "constraint": translated_text,
                "retained": True,
                "drop_reason": None,
                "equivalence_class": canonical,
            }
            entry["members"].append(member)
            formalism_members.append(member)
        if translated_ok and raw_constraints:
            compatible_formalisms.append(formalism)
        elif raw_constraints:
            incompatible_formalisms.append(
                {
                    "formalism": formalism,
                    "dropped_constraints": formalism_dropped,
                    "drop_reasons": formalism_reasons,
                }
            )
            if formalism in (source, target):
                for constraint in formalism_dropped:
                    if constraint not in dropped:
                        dropped.append(constraint)
                    drop_reasons[constraint] = formalism_reasons.get(
                        constraint, "dropped_constraints"
                    )
                if formalism == target:
                    target_ok = False
    equivalence_classes = [
        classes[key] for key in sorted(classes)
    ]
    quotient_representation = [row["canonical"] for row in equivalence_classes]
    target_compatible = bool(target in compatible_formalisms or not raw_constraints)
    source_compatible = bool(source in compatible_formalisms or not raw_constraints)
    retention_ok = bool(target_ok and source_compatible and target_compatible)
    mismatch = bool(dropped or data.get("translation_semantic_mismatch") is True)
    vetoes: List[str] = []
    if dropped:
        vetoes.append("dropped_constraints")
    if mismatch:
        vetoes.append("translation_semantic_mismatch")
    if spec_drift:
        vetoes.append("spec_drift")
    jointly_analyzable = bool(
        source_compatible and target_compatible and retention_ok and not mismatch
    )
    bridge_id = "ndb_" + hashlib.sha256(
        json.dumps(
            {
                "source": source,
                "target": target,
                "quotient": quotient_representation,
                "unit_signature": unit_signature,
                "constraints": raw_constraints,
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()[:16]
    boundary_status = "vetoed" if vetoes else (
        "bounded_non_dual_bridge" if jointly_analyzable else "partial_explicit_bridge"
    )
    return {
        "ok": not vetoes,
        "non_dual_bridge_id": bridge_id,
        "source_formalism": source,
        "target_formalism": target,
        "formalisms_supported": list(NON_DUAL_BRIDGE_FORMALISMS),
        "compatible_formalisms": compatible_formalisms,
        "incompatible_formalisms": incompatible_formalisms,
        "formalism_availability": formalism_availability,
        "equivalence_classes": equivalence_classes,
        "quotient_representation": quotient_representation,
        "constraints": list(raw_constraints),
        "quotient_reduction": max(0, len(raw_constraints) - len(quotient_representation)),
        "dropped_constraints": dropped,
        "drop_reasons": drop_reasons,
        "constraint_retention_ok": retention_ok,
        "unit_signature": unit_signature,
        "spec_drift": spec_drift,
        "translation_semantic_mismatch": mismatch,
        "vetoes": vetoes,
        "jointly_analyzable": jointly_analyzable,
        "boundary_status": boundary_status,
        "ceiling_reason": vetoes[0] if vetoes else None,
        "physical_validation_required": bool(data.get("physical_validation_required", False)),
        "verified": False,
        "formal_proof_claimed": False,
    }


_FORMALISM_SYMMETRY_CACHE: Dict[Any, Dict[str, Any]] = {}


def formalism_bridge_symmetry() -> Dict[str, Any]:
    """Check equal bridge/veto semantics across all active solver formalisms."""
    cache_key = (
        os.environ.get("PATH", ""),
        os.environ.get("SASK_ENABLE_SIMULATORS", ""),
        os.environ.get("SASK_ENABLE_HEAVY_PROVERS", ""),
    )
    cached = _FORMALISM_SYMMETRY_CACHE.get(cache_key)
    if cached is not None:
        return json.loads(json.dumps(cached, default=str))
    bridge = non_dual_bridge(
        {
            "constraints": ["x + 1 == 2"],
            "source_formalism": "sympy",
            "target_formalism": "egraph_engine",
            "unit_signature": "kg|m",
        }
    )
    supported = list(bridge.get("formalisms_supported") or [])
    availability = dict(bridge.get("formalism_availability") or {})
    compatible = set(bridge.get("compatible_formalisms") or [])
    incompatible_rows = [
        dict(row) for row in (bridge.get("incompatible_formalisms") or []) if isinstance(row, Mapping)
    ]
    incompatible_names = {str(row.get("formalism")) for row in incompatible_rows}
    all_accounted = set(availability) == set(supported) and bool(supported)
    disjoint = not bool(compatible & incompatible_names)
    reasons_present = all(
        bool(row.get("dropped_constraints"))
        and isinstance(row.get("drop_reasons"), Mapping)
        and bool(row.get("drop_reasons"))
        for row in incompatible_rows
    )
    heavy_transparency = True
    heavy_rows: List[Dict[str, Any]] = []
    try:
        snap = solver_registry.snapshot()
        for slot in snap.get("heavy_solver_slots") or []:
            if not isinstance(slot, Mapping):
                continue
            if slot.get("slot") in ("coqc", "lean", "isabelle"):
                ok = (
                    "unprovisioned_heavy_slot" in slot
                    and "external_prover_provisioned" in slot
                    and "boundary_status" in slot
                )
                heavy_transparency = heavy_transparency and bool(ok)
                heavy_rows.append(
                    {
                        "slot": slot.get("slot"),
                        "available": bool(slot.get("available")),
                        "unprovisioned_heavy_slot": slot.get("unprovisioned_heavy_slot"),
                        "boundary_status": slot.get("boundary_status"),
                    }
                )
    except Exception:
        heavy_transparency = False
    symmetry_ok = bool(all_accounted and disjoint and reasons_present and heavy_transparency)
    result = {
        "ok": symmetry_ok,
        "formalism_bridge_symmetry_ok": symmetry_ok,
        "supported_formalisms": supported,
        "formalism_availability": availability,
        "compatible_formalisms": sorted(compatible),
        "incompatible_formalisms": sorted(incompatible_names),
        "veto_reasons_present": reasons_present,
        "formalism_partition_disjoint": disjoint,
        "heavy_slot_transparency": heavy_transparency,
        "heavy_slots": heavy_rows,
    }
    if len(_FORMALISM_SYMMETRY_CACHE) > 16:
        _FORMALISM_SYMMETRY_CACHE.clear()
    _FORMALISM_SYMMETRY_CACHE[cache_key] = json.loads(json.dumps(result, default=str))
    return result


def verify_post_hoc_witness(candidate: Mapping[str, Any]) -> Dict[str, Any]:
    """Deterministic post-hoc witness gate for pre-verbal discoveries."""
    try:
        import report_linter

        return report_linter.post_hoc_witness_decision(candidate)
    except Exception as exc:  # pragma: no cover - defensive
        return {
            "allowed": False,
            "promotable": False,
            "blocked_reason": "missing_post_hoc_witness",
            "reason": f"witness_gate_error:{type(exc).__name__}",
            "missing_fields": ["witness_gate"],
        }


def promote_pre_verbal_candidate(
    candidate: Mapping[str, Any],
    *,
    repo_root: Optional[Path | str] = None,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Promote a pre-verbal candidate only after a valid post-hoc witness."""
    raw = dict(candidate or {})
    decision = verify_post_hoc_witness(raw)
    if not decision.get("allowed"):
        return {
            "ok": False,
            "promoted": False,
            "discovery_stage": "pre_verbal_candidate",
            "promotable": False,
            "candidate_id": raw.get("candidate_id"),
            "blocked_reason": "missing_post_hoc_witness",
            "reason": decision.get("reason") or "missing_post_hoc_witness",
            "missing_fields": list(decision.get("missing_fields") or []),
            "witness_decision": decision,
            "formal_proof_claimed": False,
            "physical_validation_required": bool(raw.get("physical_validation_required", False)),
        }
    witness_payload = raw.get("witness_payload")
    digest = hashlib.sha256(
        json.dumps(witness_payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()[:24]
    promoted = {
        **raw,
        "ok": True,
        "promoted": True,
        "discovery_stage": "promoted_discovery",
        "promotable": True,
        "witness_type": decision.get("witness_type") or raw.get("witness_type"),
        "witness_payload_digest": digest,
        "post_hoc_explanation": str(raw.get("post_hoc_explanation") or ""),
        "constraint_retention_ok": True,
        "translation_semantic_mismatch": False,
        "witness_verified": True,
        "verified": True,
        "formal_proof_claimed": False,
        "blocked_reason": None,
        "physical_validation_required": bool(raw.get("physical_validation_required", False)),
        "promotion_provenance": {
            "gate": "report_linter.post_hoc_witness_decision",
            "candidate_id": raw.get("candidate_id"),
            "witness_type": decision.get("witness_type") or raw.get("witness_type"),
            "witness_payload_digest": digest,
            "promoted_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    if repo_root is not None and not dry_run:
        path = Path(repo_root) / "state" / "promoted_discoveries.json"
        try:
            existing: List[Dict[str, Any]] = []
            if path.exists():
                payload = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(payload, Mapping) and isinstance(payload.get("promoted"), list):
                    existing = [dict(x) for x in payload["promoted"] if isinstance(x, Mapping)]
            compact = {
                "candidate_id": promoted.get("candidate_id"),
                "domain": promoted.get("domain"),
                "axis": promoted.get("axis"),
                "discovery_stage": "promoted_discovery",
                "witness_type": promoted.get("witness_type"),
                "witness_payload_digest": digest,
                "post_hoc_explanation": promoted.get("post_hoc_explanation"),
                "formal_proof_claimed": False,
                "physical_validation_required": promoted.get("physical_validation_required"),
                "promoted_at": promoted["promotion_provenance"]["promoted_at"],
            }
            existing = [x for x in existing if x.get("candidate_id") != compact["candidate_id"]]
            existing.append(compact)
            existing = existing[-32:]
            atomic_write_json(
                path,
                {"version": 1, "promoted_count": len(existing), "promoted": existing},
                indent=2,
                sort_keys=True,
            )
            promoted["promotion_state_path"] = str(path)
        except Exception as exc:  # pragma: no cover - non-blocking persistence
            promoted["promotion_state_error"] = type(exc).__name__
    return promoted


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
        capability = solver_registry.obligation_capability(domain, variant, snap)
        if capability is not None:
            gap["capability_wired"] = True
            gap["capability_backend"] = capability.get("backend")
            gap["fallback_route"] = capability.get("fallback_route")
            if capability.get("unprovisioned_heavy_slot") and _heavy_fallback_metadata_valid(capability):
                gap["unprovisioned_heavy_slot"] = True
                gap["external_prover_provisioned"] = False
                gap["route_status"] = "routed_fallback"
                gap["routed_fallback"] = True
                gap["boundary_status"] = "missing_backend"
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
                gap_reason = str(gap.get("reason") or "")
                if (
                    gap_reason.startswith("optional_package_missing")
                    or gap_reason.startswith("external_toolchain_missing")
                    or gap_reason.startswith("flag_disabled")
                ):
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


def _runtime_verified_backend(name: str, entry: Optional[Mapping[str, Any]] = None) -> bool:
    """Verify a backend is actually present in the runtime, not just flagged."""
    if isinstance(entry, Mapping) and not entry.get("available"):
        return False
    try:
        return bool(solver_registry.runtime_probe(name, entry if isinstance(entry, Mapping) else None))
    except Exception:
        return False


def _gap_resolution_verified(gap: Mapping[str, Any], entry: Optional[Mapping[str, Any]] = None) -> bool:
    """Accept closure only with runtime evidence or a passing parity/counterexample check."""
    if gap.get("parity_check_passed") is True or gap.get("counterexample_check_passed") is True:
        return True
    if gap.get("runtime_verified") is True and gap.get("verified_at"):
        return True
    backend = str(gap.get("backend") or "")
    return bool(backend and _runtime_verified_backend(backend, entry))


def _heavy_fallback_metadata_valid(capability: Mapping[str, Any]) -> bool:
    """Heavy routed fallbacks must carry explicit unprovisioned metadata."""
    return bool(
        capability.get("unprovisioned_heavy_slot") is True
        and capability.get("external_prover_provisioned") is False
        and capability.get("fallback_route")
        and capability.get("boundary_status")
    )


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
    routed_fallback: List[str] = []
    blocked_closures: List[Dict[str, Any]] = []
    for gap in payload.get("gaps") or []:
        if not isinstance(gap, dict):
            continue
        backend = str(gap.get("backend") or "")
        entry = by_name.get(backend)
        reason = str(gap.get("reason") or "")
        key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        domain = str(gap.get("domain") or "")
        variant = str(gap.get("variant") or "")
        capability = solver_registry.obligation_capability(domain, variant, snap)
        if capability is not None:
            gap["capability_wired"] = True
            gap["capability_backend"] = capability.get("backend")
            gap["fallback_route"] = capability.get("fallback_route")
            if capability.get("unprovisioned_heavy_slot") and _heavy_fallback_metadata_valid(capability):
                gap["unprovisioned_heavy_slot"] = True
                gap["external_prover_provisioned"] = False
                gap["boundary_status"] = "missing_backend"
                external_tool = str(capability.get("external_prover") or "")
                if external_tool and (
                    reason.startswith("uncovered_pair")
                    or reason in ("missing_backend", "backend_unavailable", "")
                ):
                    gap["reason"] = f"external_toolchain_missing:{external_tool}"
                    reason = gap["reason"]
                if not gap.get("routed_fallback"):
                    gap["routed_fallback"] = True
                    gap["route_status"] = "routed_fallback"
                    gap["routed_at"] = now
                if key not in routed_fallback:
                    routed_fallback.append(key)
            elif capability.get("unprovisioned_heavy_slot"):
                blocked_closures.append(
                    {
                        "key": key,
                        "reason": "heavy_fallback_metadata_incomplete",
                    }
                )
        optional = reason.startswith("optional_package_missing:")
        optional_pkg = reason.split(":", 1)[1] if optional else ""
        entry_claims_available = bool(entry is not None and entry.get("available"))
        entry_verified = bool(entry_claims_available and _runtime_verified_backend(backend, entry))
        if optional and entry_verified:
            if not gap.get("resolved"):
                gap["resolved"] = True
                gap["resolved_at"] = now
                gap["resolved_reason"] = (
                    "demand_triggered_optional_install"
                    if optional_pkg in DEFERRED_PACKAGES
                    else "optional_package_available"
                )
                gap["runtime_verified"] = True
                gap["verified_at"] = now
                gap["verified_by"] = "runtime_probe"
                changed += 1
            gap["deferred"] = False
            gap["route_status"] = "closed_backend_available"
            gap.pop("closure_blocked_reason", None)
            if key not in resolved:
                resolved.append(key)
        elif optional and entry_claims_available and not entry_verified:
            gap["closure_blocked_reason"] = "backend_availability_not_verified"
            gap["closure_blocked_at"] = now
            blocked_closures.append(
                {
                    "key": key,
                    "reason": "backend_availability_not_verified",
                }
            )
            if gap.get("deferred") and not gap.get("resolved"):
                pending += 1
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
        "routed_fallback_gaps": routed_fallback,
        "blocked_closures": blocked_closures,
        "pending_deferred_gaps": pending,
        "resolved": resolved_flag,
        "demand_triggered_installs": installs,
        "escalation_counters": counters,
    }


FACADE_VERSION = 1
ACTIVE_BACKENDS: Tuple[str, ...] = (
    "stdlib_exact",
    "z3-solver",
    "sympy",
    "egraph_engine",
    "pint",
    "python-sat",
    "ortools",
)
DEFAULT_RUNTIME_CAPS: Dict[str, Any] = {
    "wall_clock_timeout_seconds": 5.0,
    "rss_mb_peak_cap": 400.0,
    "solver_memory_mb": 128.0,
    "max_bounded_k": 10000,
    "min_free_disk_mb": 50.0,
    "max_disk_usage_pct": 90.0,
    "max_inode_usage_pct": 90.0,
}
ASSIGNMENTS_PER_SECOND = 2000
BYTES_PER_ASSIGNMENT = 512
BASELINE_RSS_MB = 64.0
FORBIDDEN_FACADE_TAGS = frozenset(
    {
        "100%_proved",
        "kernel_proved",
        "physically_proven_without_testing",
        "achieved_absolute",
        "ineffable_solved",
        "ineffable_achieved",
    }
)
SURGICAL_UPGRADE_RULES: Dict[str, Any] = {}


def _runtime_caps(runtime_caps: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    caps = dict(DEFAULT_RUNTIME_CAPS)
    if isinstance(runtime_caps, Mapping):
        for key, value in runtime_caps.items():
            if value is not None:
                caps[key] = value
    return caps


def compute_bounded_dimensions(
    obligation: Optional[Mapping[str, Any]] = None,
    *,
    repo_root: Optional[Path | str] = None,
    runtime_caps: Optional[Mapping[str, Any]] = None,
    headroom: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Compute the largest runtime dimension/axis capacity k allowed by caps.

    The result is always a concrete bounded integer. Literal infinite axes are
    never claimed; requested capacities above the runtime caps are reported as
    capped with an explicit ceiling reason.
    """
    data = dict(obligation or {})
    caps = _runtime_caps(runtime_caps)
    root = Path(repo_root) if repo_root is not None else ROOT
    head: Dict[str, Any] = {}
    if isinstance(headroom, Mapping):
        head = dict(headroom)
    else:
        try:
            import ops_headroom

            head = dict(ops_headroom.headroom_summary(root) or {})
        except Exception:
            head = {}
    timeout = max(0.01, float(caps.get("wall_clock_timeout_seconds", 5.0)))
    rss_cap = max(1.0, float(caps.get("rss_mb_peak_cap", 400.0)))
    solver_mem = max(0.01, float(caps.get("solver_memory_mb", 128.0)))
    hard_max = max(1, int(caps.get("max_bounded_k", 10000)))
    min_free_disk = float(caps.get("min_free_disk_mb", 50.0))
    max_disk_pct = float(caps.get("max_disk_usage_pct", 90.0))
    max_inode_pct = float(caps.get("max_inode_usage_pct", 90.0))
    free_disk_raw = head.get("free_disk_mb")
    disk_pct_raw = head.get("disk_usage_pct")
    inode_pct_raw = head.get("inode_usage_pct")
    pressure = bool(head.get("storage_pressure_warning", False))
    disk_ok = True
    if free_disk_raw is not None:
        try:
            disk_ok = disk_ok and float(free_disk_raw) >= min_free_disk
        except (TypeError, ValueError):
            disk_ok = False
    if disk_pct_raw is not None:
        try:
            disk_ok = disk_ok and float(disk_pct_raw) < max_disk_pct
        except (TypeError, ValueError):
            disk_ok = False
    inode_ok = True
    if inode_pct_raw is not None:
        try:
            inode_ok = inode_ok and float(inode_pct_raw) < max_inode_pct
        except (TypeError, ValueError):
            inode_ok = False
    candidates: Dict[str, int] = {
        "max_k_cap": hard_max,
        "time": max(1, int(timeout * ASSIGNMENTS_PER_SECOND)),
        "memory": max(1, int(solver_mem * 1024 * 1024 / BYTES_PER_ASSIGNMENT)),
        "rss": max(0, int(max(0.0, rss_cap - BASELINE_RSS_MB) * 1024 * 1024 / BYTES_PER_ASSIGNMENT)),
    }
    if free_disk_raw is not None:
        try:
            candidates["disk"] = max(1, int(max(0.0, float(free_disk_raw)) * 1024 * 1024 * 0.05 / BYTES_PER_ASSIGNMENT))
        except (TypeError, ValueError):
            candidates["disk"] = 1
    if inode_pct_raw is not None:
        try:
            candidates["inode"] = max(1, int(max(0.0, 100.0 - float(inode_pct_raw)) * 100.0))
        except (TypeError, ValueError):
            candidates["inode"] = 1
    if pressure or not disk_ok or not inode_ok:
        candidates["headroom"] = 100 if pressure else 1000
    binding = min(candidates, key=lambda key: (candidates[key], key))
    max_bounded_k = max(1, int(candidates[binding]))
    requested_raw = data.get("requested_k")
    if requested_raw is None:
        requested_raw = data.get("dimension_capacity")
    if requested_raw is None:
        requested_raw = data.get("k")
    if requested_raw is None:
        requested_k = max_bounded_k
    else:
        try:
            requested_k = max(1, int(requested_raw))
        except (TypeError, ValueError):
            requested_k = max_bounded_k
    effective_k = min(requested_k, max_bounded_k)
    capped = requested_k > max_bounded_k
    if not capped:
        ceiling_reason = None
        boundary_status = "bounded_capacity"
    else:
        ceiling_reason = "memory_cap" if binding in ("memory", "rss") else "compute_budget"
        boundary_status = "capacity_capped"
    return {
        "version": 1,
        "requested_k": requested_k,
        "max_bounded_k": max_bounded_k,
        "effective_k": effective_k,
        "binding_cap": binding,
        "candidate_caps": candidates,
        "runtime_caps": {
            "wall_clock_timeout_seconds": timeout,
            "rss_mb_peak_cap": rss_cap,
            "solver_memory_mb": solver_mem,
            "max_bounded_k": hard_max,
        },
        "headroom": {
            "free_disk_mb": free_disk_raw,
            "disk_usage_pct": disk_pct_raw,
            "inode_usage_pct": inode_pct_raw,
            "storage_pressure_warning": pressure,
            "disk_headroom_ok": disk_ok,
            "inode_headroom_ok": inode_ok,
        },
        "literal_infinite_axes": False,
        "capped": capped,
        "boundary_status": boundary_status,
        "ceiling_reason": ceiling_reason,
    }


def _stdlib_fraction_eval(text: str) -> Any:
    from fractions import Fraction

    def visit(node: Any) -> Any:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise ValueError("non-numeric constant")
            return Fraction(str(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return value if isinstance(node.op, ast.UAdd) else -value
        if isinstance(node, ast.BinOp):
            left, right = visit(node.left), visit(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.Pow):
                return left ** right
        raise ValueError(f"unsupported fraction expression node: {type(node).__name__}")

    return visit(ast.parse(str(text), mode="eval"))


def _evaluate_active_backend(
    obligation: Mapping[str, Any],
    backend: str,
    *,
    evaluators: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if isinstance(evaluators, Mapping) and callable(evaluators.get(backend)):
        try:
            return dict(evaluators[backend](dict(obligation)) or {})
        except Exception as exc:  # pragma: no cover - defensive
            return {"outcome": "out_of_fragment", "reason": f"evaluator_error:{type(exc).__name__}"}
    kind = str(obligation.get("kind") or "").strip().lower()
    try:
        if backend == "stdlib_exact":
            if kind in ("linear", "linear_equation", "linear_q", "linear_rational") or (
                "a" in obligation and "b" in obligation and "lhs" not in obligation
            ):
                from fractions import Fraction

                a = Fraction(str(obligation.get("a", 0)))
                b = Fraction(str(obligation.get("b", 0)))
                if a == 0:
                    if b == 0:
                        return {"outcome": "unknown_undecidable", "reason": "identity_no_unique_witness"}
                    return {"outcome": "disproved_with_counterexample", "counterexample": {"a": str(a), "b": str(b)}}
                return {"outcome": "proved", "witness": {"x": str(-b / a)}}
            left = _stdlib_fraction_eval(str(obligation.get("lhs", obligation.get("expr", ""))))
            right = _stdlib_fraction_eval(str(obligation.get("rhs", "")))
            if left == right:
                return {"outcome": "proved", "witness": {"lhs": str(left), "rhs": str(right)}}
            return {"outcome": "disproved_with_counterexample", "counterexample": {"lhs": str(left), "rhs": str(right)}}
        if backend == "python-sat":
            import sat_cp_sat

            return dict(sat_cp_sat.evaluate_cnf(obligation) or {})
        if backend == "ortools":
            import sat_cp_sat

            return dict(sat_cp_sat.evaluate_cp_sat(obligation) or {})
        import scripts.seed_signal_tasks as seed_tasks

        task = dict(obligation)
        task.setdefault("backend", backend)
        task.setdefault("kind", kind)
        return dict(seed_tasks.evaluate_task(task) or {})
    except ImportError as exc:
        return {
            "outcome": "out_of_fragment",
            "unavailable": True,
            "reason": f"optional_import_missing:{getattr(exc, 'name', 'unknown')}",
        }
    except Exception as exc:
        return {"outcome": "out_of_fragment", "reason": f"evaluation_error:{type(exc).__name__}"}


def route_obligation(
    obligation: Mapping[str, Any],
    *,
    repo_root: Optional[Path | str] = None,
    cycle: int = 1,
    runtime_caps: Optional[Mapping[str, Any]] = None,
    headroom: Optional[Mapping[str, Any]] = None,
    micro_config: Optional[Mapping[str, Any]] = None,
    evaluators: Optional[Mapping[str, Any]] = None,
    parity_checker: Optional[Any] = None,
    allow_micro_fallback: bool = True,
) -> Dict[str, Any]:
    """Single bounded facade for active, micro, and heavy-slot routing."""
    root = Path(repo_root) if repo_root is not None else ROOT
    data = dict(obligation or {})
    raw_backend = str(
        data.get("backend")
        or data.get("declared_backend")
        or data.get("missing_backend")
        or ""
    ).strip().lower()
    if raw_backend in ("true", "yes", "1"):
        raw_backend = ""
    domain_key = str(data.get("domain") or "").strip().lower()
    variant_key = str(data.get("variant") or "").strip().lower()
    capability = (
        solver_registry.obligation_capability(domain_key, variant_key)
        if domain_key and variant_key
        else None
    )
    if not raw_backend and capability is not None:
        raw_backend = str(capability.get("backend") or "").strip().lower()
        if raw_backend in ("true", "yes", "1"):
            raw_backend = ""
    backend = solver_registry.resolve_backend_alias(raw_backend) if raw_backend else ""
    slot = solver_registry.heavy_slot_for_backend(raw_backend) if raw_backend else None
    entry = solver_registry.get_backend(backend) if backend else None
    if slot is not None and entry is not None:
        available = bool(entry.get("available"))
    elif slot is not None:
        available = bool(slot.get("available"))
    else:
        available = bool(entry and entry.get("available"))
    bounded = compute_bounded_dimensions(
        data, repo_root=root, runtime_caps=runtime_caps, headroom=headroom
    )
    result: Dict[str, Any] = {
        "facade_version": FACADE_VERSION,
        "ok": False,
        "verified": False,
        "decision": "blocked",
        "outcome": "out_of_fragment",
        "requested_backend": raw_backend or None,
        "backend": backend or None,
        "route": "unclassified",
        "capability_key": f"{domain_key}|{variant_key}" if capability is not None else None,
        "capability_route": dict(capability) if capability is not None else None,
        "fallback_route": capability.get("fallback_route") if capability is not None else None,
        "backend_available": bool(available),
        "missing_backend": False,
        "unprovisioned_heavy_slot": bool(
            capability is not None
            and capability.get("unprovisioned_heavy_slot")
            and not available
        ),
        "heavy_slot": dict(slot) if slot is not None else None,
        "heavy_slot_available": bool(slot.get("available")) if slot else None,
        "micro_solver_fallback_used": False,
        "micro_solver_bounded": False,
        "assurance_tags": [],
        "bounded_dimensions": bounded,
        "physical_validation_required": bool(data.get("physical_validation_required", False)),
        "spec_drift": False,
        "translation_semantic_mismatch": False,
        "constraint_retention_ok": True,
        "dropped_constraints": [],
        "constraints": data.get("constraints"),
        "counterexample_regressions": int(data.get("counterexample_regressions", 0) or 0),
        "ceiling_reason": None,
        "boundary_status": bounded.get("boundary_status", "bounded_capacity"),
    }
    if entry is not None:
        result["logic_system"] = entry.get("logic_system")
        result["axioms"] = list(entry.get("axioms") or [])
    elif slot is not None:
        result["logic_system"] = slot.get("logic_system")
        result["axioms"] = list(slot.get("axioms") or [])
    else:
        result["logic_system"] = data.get("logic_system") or "bounded exact arithmetic"
        result["axioms"] = list(data.get("axioms") or ["classical_logic"])

    route_candidates: List[str] = []
    active_or_missing = False
    if slot is not None:
        route_candidates.append("heavy_solver_slot")
        if available:
            result.update(
                route="heavy_solver_slot",
                reason="heavy_slot_available_requires_adapter",
                boundary_status="external_slot_handoff",
                unavailable=False,
            )
            active_or_missing = True
        else:
            binaries = list(slot.get("binaries") or [slot.get("slot")])
            reason = f"external_toolchain_missing:{binaries[0] if binaries else slot.get('slot')}"
            result.update(
                route="heavy_solver_slot_unavailable",
                outcome="out_of_fragment",
                unavailable=True,
                reason=reason,
                boundary_status="missing_backend",
                ceiling_reason="missing_backend",
                backend_available=False,
                missing_backend=True,
                backend_boundary_status="missing_backend",
                unprovisioned_heavy_slot=True,
                external_prover_provisioned=False,
            )
            if not result.get("fallback_route"):
                result["fallback_route"] = "unprovisioned_heavy_slot_bounded_micro_solver"
            active_or_missing = True
    elif backend and entry is not None and available:
        route_candidates.append("active_backend" if backend in ACTIVE_BACKENDS else "registered_backend")
        evaluated = _evaluate_active_backend(data, backend, evaluators=evaluators)
        result.update(evaluated)
        result["route"] = "active_backend" if backend in ACTIVE_BACKENDS else "registered_backend"
        if result.get("unavailable"):
            result["boundary_status"] = "missing_backend"
            result["ceiling_reason"] = "missing_backend"
            result["backend_available"] = False
            result["missing_backend"] = True
            result["backend_boundary_status"] = "missing_backend"
        elif str(result.get("outcome")) in ("proved", "disproved_with_counterexample"):
            result.update(
                ok=True,
                verified=True,
                decision="accepted",
                boundary_status="bounded_verified",
                backend_available=True,
                missing_backend=False,
            )
        active_or_missing = True
    else:
        diagnostic = classify_gap(
            str(data.get("domain") or "unknown"),
            str(data.get("variant") or "unknown"),
            solver_registry.snapshot(),
        )
        result.update(
            route="micro_solver_fallback" if raw_backend else "micro_solver",
            outcome="out_of_fragment",
            unavailable=True,
            reason=str(diagnostic.get("root_cause") or "missing_backend"),
            boundary_status="missing_backend",
            ceiling_reason="missing_backend",
            backend_available=False,
            missing_backend=True,
            backend_boundary_status="missing_backend",
        )
        if not result.get("fallback_route") and capability is not None:
            result["fallback_route"] = capability.get("fallback_route")
        active_or_missing = True

    micro_result: Optional[Dict[str, Any]] = None
    needs_fallback = False
    if active_or_missing:
        if slot is not None:
            needs_fallback = not available
        elif entry is not None:
            needs_fallback = not available
        else:
            needs_fallback = True
        if data.get("force_micro_solver") and not available:
            needs_fallback = True
    if allow_micro_fallback and needs_fallback:
        try:
            import micro_solver

            if micro_solver.supported_kind(data) is not None:
                cfg = dict(micro_config or {})
                cfg.setdefault("max_assignments", int(bounded.get("effective_k", 10000)))
                caps = _runtime_caps(runtime_caps)
                cfg.setdefault("timeout_seconds", float(caps.get("wall_clock_timeout_seconds", 5.0)))
                cfg.setdefault("memory_mb", float(caps.get("solver_memory_mb", 128.0)))
                micro_obligation = {
                    **data,
                    "backend": raw_backend or backend,
                    "missing_backend": True,
                    "max_assignments": int(bounded.get("effective_k", 10000)),
                }
                micro_result = micro_solver.solve_obligation(
                    micro_obligation,
                    repo_root=root,
                    cycle=int(cycle),
                    config=cfg,
                    parity_checker=parity_checker,
                )
                result["micro_solver_fallback_used"] = True
                result["micro_solver_bounded"] = bool(micro_result.get("micro_solver_bounded"))
                result["assurance_tags"] = [
                    tag for tag in (micro_result.get("assurance_tags") or []) if tag not in FORBIDDEN_FACADE_TAGS
                ]
                result["witness_checked"] = bool(micro_result.get("witness_checked"))
                result["physical_validation_required"] = bool(
                    result.get("physical_validation_required")
                    or micro_result.get("physical_validation_required")
                )
                if micro_result.get("verified"):
                    for key in (
                        "outcome",
                        "witness",
                        "counterexample",
                        "exhaust",
                        "reason",
                        "boundary_status",
                        "artifact_kind",
                        "hit_count",
                        "promotion",
                        "signature",
                        "digest",
                    ):
                        if key in micro_result:
                            result[key] = micro_result[key]
                    base_route = str(result.get("route") or "unclassified")
                    result.update(
                        ok=True,
                        verified=True,
                        decision="accepted",
                        route=(
                            base_route
                            if "micro_solver_fallback" in base_route
                            else f"{base_route}+micro_solver_fallback"
                        ),
                        unavailable=False,
                    )
                else:
                    result["outcome"] = micro_result.get("outcome", "out_of_fragment")
                    result["boundary_status"] = micro_result.get(
                        "boundary_status", result.get("boundary_status")
                    )
                    result["micro_solver_reason"] = micro_result.get("reason")
                    if micro_result.get("ceiling_reason"):
                        result["ceiling_reason"] = micro_result.get("ceiling_reason")
        except Exception as exc:  # pragma: no cover - defensive
            result["micro_solver_reason"] = f"micro_solver_error:{type(exc).__name__}"

    # Constraint retention and semantic-preservation checks.
    expected_constraints = data.get("constraints")
    if expected_constraints is None:
        kind_hint = str(data.get("kind") or "").strip().lower()
        if data.get("lhs") is not None or data.get("expr") is not None:
            expected_constraints = [f"{data.get('lhs', data.get('expr', ''))} == {data.get('rhs', '')}"]
        elif kind_hint in ("linear", "linear_equation", "linear_q", "linear_rational") or (
            "a" in data and "b" in data
        ):
            expected_constraints = [f"{data.get('a', 0)}*x + {data.get('b', 0)} == 0"]
        else:
            expected_constraints = []
    elif isinstance(expected_constraints, str):
        expected_constraints = [expected_constraints]
    else:
        expected_constraints = [str(item) for item in expected_constraints]
    actual_constraints = result.get("constraints")
    if actual_constraints is None:
        actual_constraints = list(expected_constraints)
    elif isinstance(actual_constraints, str):
        actual_constraints = [actual_constraints]
    else:
        actual_constraints = [str(item) for item in actual_constraints]
    dropped = [item for item in expected_constraints if item not in actual_constraints]
    result["constraints"] = actual_constraints
    result["expected_constraints"] = list(expected_constraints)
    result["dropped_constraints"] = dropped
    result["constraint_retention_ok"] = not dropped
    result["constraint_retention_checks"] = {
        "expected_count": len(expected_constraints),
        "actual_count": len(actual_constraints),
        "dropped": list(dropped),
        "ok": not dropped,
    }

    # Unit signature (pint) and semantic fingerprint drift check.
    try:
        import working_set

        unit_probe = {
            "unit_signature": data.get("unit_signature"),
            "lhs": data.get("lhs"),
            "rhs": data.get("rhs"),
        }
        kind_word = str(data.get("kind") or "").strip().lower()
        domain_word = str(data.get("domain") or "").strip().lower()
        is_unit_scope = (
            backend == "pint"
            or raw_backend == "pint"
            or kind_word == "unit_check"
            or domain_word in ("units", "physics", "dimensional_analysis", "electronics")
        )
        if data.get("unit_signature") is not None:
            result["unit_signature"] = str(data.get("unit_signature"))
        elif is_unit_scope and backend == "pint" and not available:
            result["unit_signature"] = "pint_unavailable"
        elif is_unit_scope:
            result["unit_signature"] = working_set._unit_signature(unit_probe)
        else:
            result["unit_signature"] = "dimensionless"
        fingerprint = working_set.semantic_fingerprint(
            {
                "spec": {k: data.get(k) for k in sorted(data) if k not in ("force_micro_solver",)},
                "logic_system": result.get("logic_system"),
                "axioms": result.get("axioms"),
                "constraints": actual_constraints,
                "unit_signature": result.get("unit_signature"),
            }
        )
        expected_fp = data.get("expected_fingerprint")
        spec_drift = bool(data.get("spec_drift") is True or result.get("spec_drift") is True)
        if isinstance(expected_fp, Mapping):
            for field in ("spec_hash", "unit_signature", "axiom_set_hash", "logic_system"):
                wanted = expected_fp.get(field)
                if wanted is not None and str(wanted) != str(fingerprint.get(field)):
                    spec_drift = True
        result["spec_drift"] = spec_drift
        result["semantic_fingerprint"] = fingerprint
    except Exception:  # pragma: no cover - defensive
        result.setdefault("unit_signature", str(data.get("unit_signature") or "dimensionless"))
        result["spec_drift"] = bool(data.get("spec_drift") is True or result.get("spec_drift") is True)

    # Cross-formalism translation vetoes when source/target formalisms are given.
    cross_translation: Optional[Dict[str, Any]] = None
    if data.get("source_formalism") and data.get("target_formalism"):
        cross_translation = translate_obligation(
            data,
            str(data.get("source_formalism")),
            str(data.get("target_formalism")),
        )
        result["cross_translation"] = cross_translation
        if not data.get("unit_signature") and cross_translation.get("unit_signature"):
            result["unit_signature"] = cross_translation["unit_signature"]
        if cross_translation.get("spec_drift"):
            result["spec_drift"] = True
        cross_dropped = list(cross_translation.get("dropped_constraints") or [])
        for item in cross_dropped:
            if item not in dropped:
                dropped.append(item)
        result["dropped_constraints"] = list(dropped)
        result["constraint_retention_ok"] = bool(not dropped and cross_translation.get("constraint_retention_ok", True))
        result["constraint_retention_checks"] = {
            "expected_count": len(expected_constraints),
            "actual_count": len(actual_constraints),
            "dropped": list(dropped),
            "ok": not dropped,
            "cross_translation_ok": bool(cross_translation.get("ok")),
        }
        if cross_translation.get("translation_semantic_mismatch"):
            result["translation_semantic_mismatch"] = True

    # Non-dual equivalence/quotient bridge when formalisms are present or requested.
    if (
        (data.get("source_formalism") and data.get("target_formalism"))
        or data.get("non_dual_bridge")
    ):
        bridge = non_dual_bridge(data)
        result["non_dual_bridge"] = bridge
        result["non_dual_bridge_id"] = bridge["non_dual_bridge_id"]
        result["non_dual_equivalence_classes"] = bridge["quotient_representation"]
        result["non_dual_jointly_analyzable"] = bridge["jointly_analyzable"]
        if bridge.get("spec_drift"):
            result["spec_drift"] = True
        if bridge.get("translation_semantic_mismatch"):
            result["translation_semantic_mismatch"] = True
        for item in bridge.get("dropped_constraints") or []:
            if item not in dropped:
                dropped.append(item)
        result["dropped_constraints"] = list(dropped)
        if not bridge.get("constraint_retention_ok", True):
            result["constraint_retention_ok"] = False

    parity_mismatch = bool(
        data.get("translation_semantic_mismatch") is True
        or result.get("translation_semantic_mismatch") is True
    )
    if callable(parity_checker):
        try:
            parity_value = parity_checker()
            if isinstance(parity_value, Mapping):
                parity_mismatch = parity_mismatch or bool(
                    parity_value.get("translation_semantic_mismatch", False)
                )
            else:
                parity_mismatch = parity_mismatch or bool(parity_value)
        except Exception:
            parity_mismatch = True
    elif isinstance(parity_checker, Mapping):
        parity_mismatch = parity_mismatch or bool(
            parity_checker.get("translation_semantic_mismatch", False)
        )
    result["translation_semantic_mismatch"] = parity_mismatch

    unit_mismatch = bool(
        data.get("unit_mismatch") is True
        or data.get("silent_unit_conversion") is True
        or result.get("silent_unit_conversion") is True
        or result.get("units_valid") is False
    )
    ambiguous = bool(
        data.get("ambiguity") is True
        or data.get("ambiguous") is True
        or result.get("ambiguity") is True
        or result.get("ambiguous") is True
        or str(result.get("reason") or "") in ("ambiguous", "ambiguity", "unit_ambiguous")
    )
    forbidden_tags = [
        tag
        for tag in (result.get("assurance_tags") or [])
        if str(tag) in FORBIDDEN_FACADE_TAGS
    ]
    if forbidden_tags:
        result["assurance_tags"] = [
            tag for tag in (result.get("assurance_tags") or []) if str(tag) not in FORBIDDEN_FACADE_TAGS
        ]
    vetoes: List[str] = []
    if result.get("spec_drift"):
        vetoes.append("spec_drift")
    if unit_mismatch:
        vetoes.append("unit_mismatch")
    if ambiguous:
        vetoes.append("ambiguity")
    if parity_mismatch:
        vetoes.append("translation_semantic_mismatch")
    if dropped:
        vetoes.append("dropped_constraints")
    if int(result.get("counterexample_regressions", 0) or 0) > 0 or data.get("counterexample_regression") is True:
        vetoes.append("counterexample_regression")
    if forbidden_tags:
        vetoes.append("forbidden_assurance_tag")
    if vetoes:
        raw_outcome = result.get("outcome")
        result.update(
            ok=False,
            verified=False,
            decision="vetoed",
            raw_outcome=raw_outcome,
            outcome="out_of_fragment",
            boundary_status="vetoed",
            veto_reasons=vetoes,
            spec_drift=bool(result.get("spec_drift") or "spec_drift" in vetoes),
            translation_semantic_mismatch=bool(
                result.get("translation_semantic_mismatch") or "translation_semantic_mismatch" in vetoes
            ),
        )
        if result.get("ceiling_reason") is None:
            result["ceiling_reason"] = "boundary_status"

    kind_lower = str(data.get("kind") or "").strip().lower()
    domain_lower = str(data.get("domain") or "").strip().lower()
    if (
        backend == "pint"
        or raw_backend == "pint"
        or kind_lower == "unit_check"
        or domain_lower in ("units", "physics", "dimensional_analysis", "electronics")
        or bool(data.get("physical_validation_required"))
    ):
        result["physical_validation_required"] = True
    try:
        import ceiling_contract

        ceiling_contract.apply_ceiling(
            result,
            backend_available=bool(available or result.get("verified")),
            physical_domain=bool(result.get("physical_validation_required")),
            backend=backend or raw_backend,
        )
    except Exception:  # pragma: no cover - defensive
        result.setdefault("ceiling_reason", None)
    # Bounded ineffability escalation ladder for unrepresentable/out-of-scope
    # or axiom-gap obligations. It never overrides honest abstention.
    boundary_word = str(result.get("boundary_status") or data.get("boundary_status") or "").lower()
    ceiling_word = str(result.get("ceiling_reason") or data.get("ceiling_reason") or "").lower()
    escalation_trigger = bool(
        boundary_word in ("unrepresentable", "out_of_scope")
        or ceiling_word in ("unrepresentable", "out_of_scope", "missing_axioms", "resource_capped")
        or data.get("missing_axioms")
        or result.get("missing_axioms")
        or data.get("escalate_boundary")
    )
    if escalation_trigger:
        try:
            import insider_defect_router as _idr

            escalation = _idr.escalate_boundary_case(
                {
                    **data,
                    "boundary_status": boundary_word or "out_of_scope",
                    "ceiling_reason": result.get("ceiling_reason") or data.get("ceiling_reason"),
                    "missing_axioms": list(
                        data.get("missing_axioms") or result.get("missing_axioms") or []
                    ),
                    "paradox_class": data.get("paradox_class") or result.get("paradox_class"),
                    "minimal_witness": result.get("minimal_witness") or data.get("minimal_witness"),
                    "constraints": result.get("constraints") or data.get("constraints"),
                    "lhs": data.get("lhs"),
                    "rhs": data.get("rhs"),
                    "unit_signature": result.get("unit_signature") or data.get("unit_signature"),
                    "physical_validation_required": bool(
                        result.get("physical_validation_required")
                        or data.get("physical_validation_required")
                    ),
                },
                source_formalism=data.get("source_formalism"),
                target_formalism=data.get("target_formalism"),
                repo_root=root,
                cycle=int(cycle),
                prior_attempts=int(data.get("escalation_prior_attempts", 0) or 0),
            )
            result["ineffability_escalation"] = escalation
            result["boundary_resolution_ladder"] = {
                "resolution_status": escalation.get("resolution_status"),
                "resolved_boundary": escalation.get("resolved_boundary"),
                "abstained": escalation.get("abstained"),
                "boundary_status": escalation.get("boundary_status"),
                "ceiling_reason": escalation.get("ceiling_reason"),
                "missing_axioms": list(escalation.get("missing_axioms") or []),
                "minimal_witness": escalation.get("minimal_witness"),
                "non_dual_bridge_id": escalation.get("non_dual_bridge_id"),
                "steps": [
                    {"step": s.get("step"), "name": s.get("name"), "status": s.get("status")}
                    for s in (escalation.get("ladder_steps") or [])
                ],
                "circuit_breaker_tripped": escalation.get("circuit_breaker_tripped"),
            }
            if escalation.get("abstained"):
                # Preserve honest boundary tags; never mask an abstention.
                result["boundary_status"] = escalation.get("boundary_status") or result.get("boundary_status")
                result["ceiling_reason"] = escalation.get("ceiling_reason") or result.get("ceiling_reason")
                result["missing_axioms"] = list(escalation.get("missing_axioms") or [])
                result["minimal_witness"] = escalation.get("minimal_witness")
                result["abstained"] = True
            elif escalation.get("resolved_boundary"):
                result["boundary_status"] = escalation.get("boundary_status")
                result["ceiling_reason"] = escalation.get("ceiling_reason")
                result["resolved_boundary_representability"] = True
        except Exception:  # pragma: no cover - non-blocking hook
            result["ineffability_escalation"] = {"ok": False, "reason": "escalation_unavailable"}
    return result


def solve_obligation(obligation: Mapping[str, Any], **kwargs: Any) -> Dict[str, Any]:
    """Alias for :func:`route_obligation` for unified facade callers."""
    return route_obligation(obligation, **kwargs)


def facade_snapshot(
    repo_root: Optional[Path | str] = None,
    *,
    runtime_caps: Optional[Mapping[str, Any]] = None,
    headroom: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    snap = solver_registry.snapshot()
    bounded = compute_bounded_dimensions(
        {}, repo_root=repo_root, runtime_caps=runtime_caps, headroom=headroom
    )
    active = [name for name in ACTIVE_BACKENDS if name in set(snap.get("available") or [])]
    return {
        "version": FACADE_VERSION,
        "active_backends": active,
        "heavy_solver_slots": list(snap.get("heavy_solver_slots") or []),
        "obligation_capability_routes": list(
            snap.get("obligation_capability_routes") or []
        ),
        "max_bounded_k": bounded.get("max_bounded_k"),
        "runtime_caps": dict(bounded.get("runtime_caps") or {}),
        "literal_infinite_axes": False,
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

# Skill pointer (loaded on demand only; never imported by this module).
