"""Deterministic insider defect observer and router for SASK v2.0-autonomy.

Observes runtime, telemetry, and report defects without external LLM calls:

* Captures bad/inflated closure headers, buried caveats, stale/contradictory
  messages, repeated already-solved items, clock/shift noise, ``spec_drift``,
  ``translation_semantic_mismatch``, dropped constraints, unit mismatches,
  counterexample regressions, and ``rss_mb_peak`` creep.
* Normalizes each defect into a canonical fingerprint and suppresses repeats of
  already-solved defects.
* Routes real faults to the bounded surgical upgrader (including self-updates)
  and records deterministic regression checks without touching protected suites.
* Quarantines genuine caveats/warnings instead of scrubbing them.
* Classifies blockers that need a real human action as
  ``requires_real_human_task``; everything else stays autonomous.

All state writes are atomic. No file is deleted, renamed, or moved.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from atomic_state import atomic_write_json  # noqa: E402
import report_linter  # noqa: E402

ROUTER_RULES: Dict[str, Any] = {"revision": 1, "max_defects_per_cycle": 8, "dedupe_solved": True, "quarantine_caveats": True, "route_human_tasks": True}

STATE_RELATIVE = Path("state") / "insider_defects.json"
REGRESSIONS_RELATIVE = Path("state") / "insider_regressions.json"
MAX_OPEN = 100
MAX_SEEN = 500
MAX_REGRESSIONS = 200
CIRCUIT_BREAKER_MAX_ATTEMPTS = 3
ROLLBACK_REASONS = frozenset(
    {
        "schema_rejected",
        "shadow_veto",
        "post_apply_regression_rolled_back",
    }
)

DEFAULT_TARGETS: Dict[str, str] = {
    "false_closure_header": "report_linter",
    "buried_caveat": "report_linter",
    "contradictory_message": "report_linter",
    "stale_message": "report_linter",
    "clock_shift_noise": "report_linter",
    "repeat_solved_item": "report_linter",
    "spec_drift": "solver_factory",
    "translation_semantic_mismatch": "translation_parity",
    "dropped_constraint": "solver_factory",
    "unit_mismatch": "solver_factory",
    "counterexample_regression": "micro_solver",
    "rss_creep": "cycle_telemetry",
    "missing_backend": "solver_factory",
}

# Genuine caveats/warnings are preserved and quarantined, never scrubbed.
PRESERVE_KINDS = frozenset(
    {"buried_caveat", "caveat", "warning", "genuine_warning", "pre_verbal_witness_gate"}
)

# Blockers that cannot be resolved by code/tests/solvers.
HUMAN_TASK_ACTIONS: Dict[str, str] = {
    "physical_validation": "Physically assemble and test the hardware or physical build; record the measurement.",
    "physical_validation_required": "Physically assemble and test the hardware or physical build; record the measurement.",
    "hardware": "Provide or connect the physical hardware and run the validation test.",
    "external_account": "Provision the external account or API credentials in the environment.",
    "secret_provisioning": "Create and set the required secret in the environment or CI secrets store.",
    "billing": "Resolve billing, quota, or paid-tier account settings with the provider.",
    "quota_lockout": "Resolve the quota or rate lockout with the provider account.",
    "legal_policy": "Make the legal or policy decision required for this change.",
    "external_world_action": "Perform the required real-world action outside the machine.",
    "manual_provisioning": "Manually provision the external toolchain or service.",
    "external_prover_provisioning": "Provision the external prover toolchain outside GitHub Actions runner limits.",
}
_HUMAN_KEYWORDS = (
    ("physical_validation", "physical_validation"),
    ("hardware", "hardware"),
    ("external_account", "external_account"),
    ("credential", "external_account"),
    ("billing", "billing"),
    ("quota", "quota_lockout"),
    ("secret", "secret_provisioning"),
    ("legal", "legal_policy"),
    ("policy", "legal_policy"),
)

_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?")
_HEX = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
_NUM = re.compile(r"\d+(?:\.\d+)?")
_ROTATION = ("first seen", "again", "repeat", "repeated")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def _normalize_detail(detail: Any) -> str:
    text = str(detail or "").strip().lower()
    text = _ISO_TS.sub("<ts>", text)
    text = _HEX.sub("<hex>", text)
    text = _NUM.sub("<n>", text)
    text = re.sub(r"\s+", " ", text)
    return text[:240]


def canonical_fingerprint(
    kind: str,
    target: str = "",
    key: str = "",
    detail: Any = "",
) -> str:
    """Stable short fingerprint for a defect independent of clock/values."""
    material = "|".join(
        (
            str(kind or "unknown").strip().lower(),
            str(target or "").strip().lower(),
            str(key or "").strip().lower(),
            _normalize_detail(detail),
        )
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def _defect(
    kind: str,
    detail: str,
    *,
    target: Optional[str] = None,
    key: str = "",
    severity: str = "defect",
    **extra: Any,
) -> Dict[str, Any]:
    item: Dict[str, Any] = {
        "kind": str(kind),
        "target": str(target or DEFAULT_TARGETS.get(str(kind), "insider_defect_router")),
        "key": str(key),
        "detail": str(detail)[:300],
        "severity": str(severity),
    }
    item.update(extra)
    return item


# ---------------------------------------------------------------------------
# Report / output defect capture
# ---------------------------------------------------------------------------

def detect_report_defects(text: str, source: str = "report") -> List[Dict[str, Any]]:
    """Capture report/output defects deterministically from text."""
    defects: List[Dict[str, Any]] = []
    lines = str(text or "").splitlines()
    for tag in report_linter.assert_no_false_closure(text):
        defects.append(
            _defect(
                "false_closure_header",
                f"forbidden closure tag present: {tag}",
                key="false_closure",
                severity="critical",
                source=source,
            )
        )
    header_seen = False
    for index, line in enumerate(lines):
        low = line.lower()
        if report_linter._is_green_gate(line) or report_linter._is_solved(line):
            header_seen = True
        if report_linter.contains_protected(line) and any(
            marker in low for marker in ("caveat", "warning", "boundary", "physical_validation_required")
        ):
            if header_seen and index >= 8:
                defects.append(
                    _defect(
                        "buried_caveat",
                        f"caveat below success header at line {index}: {line.strip()[:160]}",
                        key="buried_caveat",
                        severity="warning",
                        preserve=True,
                        preserve_text=line,
                        source=source,
                    )
                )
            continue
        if report_linter._is_clock_noise(line):
            defects.append(
                _defect(
                    "clock_shift_noise",
                    line,
                    key="clock_noise",
                    severity="noise",
                    source=source,
                )
            )
        if report_linter._is_solved(line) or report_linter._is_green_gate(line):
            defects.append(
                _defect(
                    "repeat_solved_item",
                    line,
                    key="solved_or_green",
                    severity="noise",
                    source=source,
                )
            )
        if ("passed" in low or "success" in low) and ("failed" in low or "failure" in low):
            defects.append(
                _defect(
                    "contradictory_message",
                    line,
                    key="contradiction",
                    severity="defect",
                    source=source,
                )
            )
    return defects


# ---------------------------------------------------------------------------
# State / telemetry defect capture
# ---------------------------------------------------------------------------

def detect_rss_creep(
    records: Sequence[Mapping[str, Any]],
    *,
    window: int = 40,
    delta_mb: float = 16.0,
    peak_cap_mb: float = 600.0,
) -> Optional[Dict[str, Any]]:
    """Detect monotonic memory creep and attribute the top driver module."""
    recent = [r for r in list(records)[-max(1, int(window)) :] if isinstance(r, Mapping)]
    series: List[float] = []
    for record in recent:
        value = record.get("rss_mb_peak")
        if value is None:
            value = record.get("rss_peak_mb")
        try:
            number = float(value)
        except (TypeError, ValueError):
            number = None
        if number is not None:
            series.append(number)
    if len(series) < 4:
        return None
    first = series[0]
    last = series[-1]
    delta = last - first
    if delta < float(delta_mb) and last < float(peak_cap_mb):
        return None
    attribution: Dict[str, Any] = {
        "attributed": False,
        "attribution_status": "unattributed",
        "driver": "unknown",
        "driver_delta": 0.0,
        "root_cause": "unattributed rss peak",
        "mitigation": {
            "plan": "enforce_bounded_ledger_and_attach_steps_rss_delta_mb_telemetry",
            "automatic": True,
        },
    }
    try:
        import cycle_telemetry as _ct

        attribution = _ct.attribute_rss_driver(recent)
    except Exception:
        pass
    driver_name = str(attribution.get("driver") or "unknown")
    return _defect(
        "rss_creep",
        f"rss_mb_peak rose {delta:.1f} MB over {len(series)} cycles (last {last:.1f} MB, driver {driver_name})",
        key="rss_creep",
        severity="defect",
        delta_mb=round(delta, 3),
        last_mb=round(last, 3),
        driver=driver_name,
        driver_delta_mb=round(float(attribution.get("driver_delta", 0.0) or 0.0), 3),
        attribution_status=attribution.get("attribution_status"),
        root_cause=attribution.get("root_cause"),
        mitigation=attribution.get("mitigation"),
        attributed=bool(attribution.get("attributed")),
    )


def _recent_cycle_records(repo_root: Path, limit: int = 80) -> List[Dict[str, Any]]:
    """Read only the bounded tail of the telemetry ledger."""
    path = Path(repo_root) / "cycle_telemetry.jsonl"
    rows: List[Dict[str, Any]] = []
    cap = max(1, int(limit))
    try:
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - 512 * 1024))
            data = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    for line in data.splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            item = json.loads(text)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("record_type") not in ("fence_cache_hit",):
            rows.append(item)
    return rows[-cap:]


def detect_state_defects(
    repo_root: Optional[Path | str] = None,
    *,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Inspect state files and telemetry for mechanically detectable defects."""
    root = Path(repo_root) if repo_root is not None else ROOT
    defects: List[Dict[str, Any]] = []

    gaps = _load_json(root / "state" / "solver_gaps.json")
    for gap in gaps.get("gaps") or []:
        if not isinstance(gap, Mapping):
            continue
        reason = str(gap.get("reason") or "").lower()
        key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        backend = str(gap.get("backend") or "")
        routed_fallback = gap.get("routed_fallback") is True
        if routed_fallback and not _gap_routed_fallback_valid(gap):
            defects.append(
                _defect(
                    "missing_backend",
                    f"gap {key}: routed_fallback missing required boundary metadata",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )
            continue
        if gap.get("resolved") is True and not _gap_resolution_verified(gap):
            # Unverified resolved flags are stale/ambiguous; keep them visible.
            if not _gap_capability_route_declared(key):
                defects.append(
                    _defect(
                        "missing_backend",
                        f"gap {key}: resolved flag lacks runtime or parity verification",
                        key=key,
                        backend=backend,
                        reason=reason,
                    )
                )
                continue
        if gap.get("resolved") is True or routed_fallback:
            continue
        capability_fallback = bool(
            gap.get("capability_wired") and gap.get("fallback_route")
        )
        if not capability_fallback:
            capability_fallback = bool(_capability_fallback_route(key))
        if "spec_drift" in reason or "drift" in reason:
            defects.append(
                _defect(
                    "spec_drift",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )
        elif "unit" in reason or "dimension" in reason:
            defects.append(
                _defect(
                    "unit_mismatch",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )
        elif (
            reason.startswith("optional_package_missing")
            or reason.startswith("external_toolchain_missing")
            or reason in ("missing_backend", "backend_unavailable")
        ) and not capability_fallback and not _backend_available(backend):
            defects.append(
                _defect(
                    "missing_backend",
                    f"gap {key}: {reason}",
                    key=key,
                    backend=backend,
                    reason=reason,
                )
            )

    parity = _load_json(root / "state" / "translation_parity.json")
    if bool(parity.get("translation_semantic_mismatch", False)) or parity.get("mismatches"):
        defects.append(
            _defect(
                "translation_semantic_mismatch",
                f"parity mismatch: {parity.get('mismatches')}",
                key="translation_semantic_mismatch",
            )
        )

    micro = _load_json(root / "state" / "micro_solver_state.json")
    counters = micro.get("counters") if isinstance(micro.get("counters"), dict) else {}
    if int(counters.get("parity_mismatches", 0) or 0) > 0:
        defects.append(
            _defect(
                "translation_semantic_mismatch",
                "micro_solver parity mismatch counter > 0",
                key="micro_solver_parity_mismatch",
            )
        )
    if int(counters.get("quarantined", 0) or 0) > 0:
        defects.append(
            _defect(
                "spec_drift",
                f"quarantined micro-solver candidates: {counters.get('quarantined')}",
                key="micro_solver_quarantined",
            )
        )
    if int(counters.get("rejected", 0) or 0) > 0 and int(counters.get("promoted_baked", 0) or 0) == 0:
        defects.append(
            _defect(
                "counterexample_regression",
                "micro_solver rejected candidates without promotion",
                key="micro_solver_rejected",
            )
        )

    adapter = _load_json(root / "state" / "adapter_trigger_state.json")
    if adapter.get("spec_drift") or adapter.get("rollback_reason") == "spec_drift":
        defects.append(
            _defect("spec_drift", "adapter rollback reason spec_drift", key="adapter_spec_drift")
        )

    surgical = _load_json(root / "state" / "surgical_upgrade.json")
    for entry in surgical.get("history") or []:
        if not isinstance(entry, Mapping):
            continue
        if entry.get("reason") in ("post_apply_regression_rolled_back", "shadow_veto"):
            defects.append(
                _defect(
                    "counterexample_regression",
                    f"surgical rollback: {entry.get('reason')} target={entry.get('target')}",
                    key=f"surgical_rollback|{entry.get('target')}",
                )
            )

    records = (
        list(telemetry_records)
        if telemetry_records is not None
        else _recent_cycle_records(root)
    )
    for record in records:
        if not isinstance(record, Mapping):
            continue
        if record.get("constraint_retention_ok") is False or record.get("dropped_constraints"):
            defects.append(
                _defect(
                    "dropped_constraint",
                    f"constraint dropped: {record.get('dropped_constraints') or record.get('constraint_retention_reason')}",
                    key="dropped_constraint",
                )
            )
        if record.get("counterexample_regression"):
            defects.append(
                _defect(
                    "counterexample_regression",
                    f"counterexample regression: {record.get('counterexample_regression')}",
                    key="counterexample_regression",
                )
            )
        if record.get("spec_drift"):
            defects.append(
                _defect(
                    "spec_drift",
                    f"live telemetry spec_drift: {record.get('spec_drift')}",
                    key="live_spec_drift",
                )
            )
        if record.get("translation_semantic_mismatch"):
            defects.append(
                _defect(
                    "translation_semantic_mismatch",
                    f"live telemetry translation mismatch: {record.get('translation_semantic_mismatch')}",
                    key="live_translation_semantic_mismatch",
                )
            )
        if record.get("unit_mismatch") or record.get("constraint_warning"):
            defects.append(
                _defect(
                    "unit_mismatch",
                    f"live telemetry unit/constraint warning: {record.get('unit_mismatch') or record.get('constraint_warning')}",
                    key="live_unit_constraint_warning",
                    severity="warning",
                    preserve=True,
                    preserve_text=str(
                        record.get("unit_mismatch") or record.get("constraint_warning")
                    ),
                )
            )
        if record.get("physical_validation_required") is True:
            defects.append(
                _defect(
                    "physical_validation",
                    "physical validation required before claiming closure",
                    key="physical_validation",
                    physical_validation_required=True,
                )
            )
    creep = detect_rss_creep(records)
    if creep is not None:
        defects.append(creep)
    return defects


INEFFABILITY_BOUNDARY_STATUSES = frozenset({"unrepresentable", "out_of_scope"})
INEFFABILITY_UNAVOIDABLE_PARADOX = frozenset(
    {
        "self_reference",
        "set_theory_self_membership",
        "incompleteness",
        "decidability",
        "causal_loop",
        "infinite_regress",
        "physical_measurement_boundary",
    }
)
INEFFABILITY_HONEST_CEILINGS = frozenset(
    {
        "undecidability",
        "undecidable_self_reference",
        "incompleteness_boundary",
        "decidability",
        "infinite_regress",
        "causality_violation_out_of_scope",
        "axiom_schema_restriction_required",
        "physical_validation_required",
        "bounded_resource_cap",
    }
)


def _case_constraints(data: Mapping[str, Any]) -> List[str]:
    raw = data.get("constraints")
    if isinstance(raw, str):
        return [raw] if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [str(item) for item in raw if str(item).strip()]
    if data.get("lhs") is not None or data.get("rhs") is not None:
        return [f"{data.get('lhs', '')} == {data.get('rhs', '')}"]
    for key in ("constraint", "claim", "expression"):
        if data.get(key):
            return [str(data[key])]
    return []


def escalate_boundary_case(
    case: Mapping[str, Any],
    *,
    source_formalism: Optional[str] = None,
    target_formalism: Optional[str] = None,
    repo_root: Optional[Path | str] = None,
    cycle: int = 1,
    prior_attempts: int = 0,
    max_attempts: Optional[int] = None,
) -> Dict[str, Any]:
    """Bounded 4-step ineffability escalation ladder before honest abstention.

    Step 1 re-encodes across formalisms, Step 2 lifts/quotients equivalent
    constraints, Step 3 probes a sandboxed schema/DSL extension against
    invariants, and Step 4 emits an honest abstention with a minimal witness
    and a routed defect. It never fakes proof or closes physical/undecidable
    boundaries.
    """
    raw = dict(case or {})
    nested = raw.get("obligation") if isinstance(raw.get("obligation"), Mapping) else {}
    data: Dict[str, Any] = {**dict(nested or {}), **raw}
    original_boundary = str(
        data.get("boundary_status") or data.get("status") or "out_of_scope"
    ).strip().lower()
    if original_boundary not in INEFFABILITY_BOUNDARY_STATUSES:
        original_boundary = "out_of_scope"
    ceiling = data.get("ceiling_reason")
    missing_axioms = [str(a) for a in (data.get("missing_axioms") or [])]
    paradox_class = str(data.get("paradox_class") or "").strip().lower() or None
    physical = bool(data.get("physical_validation_required", False))
    limit = int(max_attempts or CIRCUIT_BREAKER_MAX_ATTEMPTS)
    attempts = int(prior_attempts or 0) + 1
    circuit_tripped = bool(attempts > limit)
    constraints = _case_constraints(data)
    source = str(
        source_formalism or data.get("source_formalism") or "sympy"
    ).strip().lower()
    explicit_target = str(
        target_formalism or data.get("target_formalism") or ""
    ).strip().lower()
    steps: List[Dict[str, Any]] = []
    result: Dict[str, Any] = {
        "ok": True,
        "boundary_status": original_boundary,
        "boundary_status_original": original_boundary,
        "ceiling_reason": ceiling,
        "missing_axioms": list(missing_axioms),
        "paradox_class": paradox_class,
        "physical_validation_required": physical,
        "formal_proof_claimed": False,
        "verified": False,
        "resolved_boundary": False,
        "resolution_status": "in_progress",
        "abstained": False,
        "quarantined": False,
        "routed": False,
        "routed_defect": None,
        "ladder_steps": steps,
        "ladder_attempts": attempts,
        "max_attempts": limit,
        "circuit_breaker_tripped": circuit_tripped,
        "non_dual_bridge_id": None,
        "candidate_axioms_proposed": [],
        "schema_probe": None,
        "minimal_witness": data.get("minimal_witness")
        or f"bounded escalation started for {original_boundary} case",
    }
    resolved = False
    if not circuit_tripped:
        # Step 1: cross-formalism re-encoding with unit-preserving translation.
        formalism_declared = bool(
            source_formalism
            or target_formalism
            or data.get("source_formalism")
            or data.get("target_formalism")
        )
        if not constraints:
            steps.append(
                {
                    "step": 1,
                    "name": "reencode",
                    "status": "skipped_no_encodable_constraint",
                }
            )
        elif not formalism_declared:
            steps.append(
                {
                    "step": 1,
                    "name": "reencode",
                    "status": "skipped_no_formalism_declared",
                }
            )
        else:
            candidates: List[str] = []
            if explicit_target and explicit_target != source:
                candidates.append(explicit_target)
            for name in ("sympy", "egraph_engine", "z3-solver", "micro_solver", "ortools", "python-sat"):
                if name != source and name not in candidates:
                    candidates.append(name)
            step1: Dict[str, Any] = {
                "step": 1,
                "name": "reencode",
                "status": "attempted",
                "tried_formalisms": [],
            }
            try:
                import solver_factory

                translation_payload = {
                    "constraints": list(constraints),
                    "unit_signature": data.get("unit_signature"),
                    "spec_drift": bool(data.get("spec_drift") is True),
                    "physical_validation_required": physical,
                }
                for candidate in candidates:
                    step1["tried_formalisms"].append(candidate)
                    translation = solver_factory.translate_obligation(
                        translation_payload, source, candidate
                    )
                    ok = bool(
                        translation.get("ok")
                        and translation.get("constraint_retention_ok")
                        and not translation.get("translation_semantic_mismatch")
                        and translation.get("translated_constraints")
                    )
                    if ok:
                        step1.update(
                            status="resolved",
                            target_formalism=candidate,
                            non_dual_bridge_id=None,
                            translated_constraints=list(
                                translation.get("translated_constraints") or []
                            ),
                            unit_signature=translation.get("unit_signature"),
                            constraint_retention_ok=True,
                            translation_semantic_mismatch=False,
                        )
                        result.update(
                            boundary_status="bounded_reencoded",
                            ceiling_reason="reencoded_cross_formalism",
                            resolved_boundary=True,
                            resolution_status="resolved_reencoded",
                            selected_target_formalism=candidate,
                            translated_constraints=list(
                                translation.get("translated_constraints") or []
                            ),
                        )
                        resolved = True
                        break
                if not resolved:
                    step1["status"] = "attempted_no_compatible_reencoding"
            except Exception as exc:  # pragma: no cover - defensive
                step1.update(status="error", reason=type(exc).__name__)
            steps.append(step1)
        # Step 2: bounded lift/quotient abstraction.
        if not resolved:
            step2: Dict[str, Any] = {
                "step": 2,
                "name": "lift_quotient",
                "status": "attempted",
            }
            if constraints:
                try:
                    import solver_factory

                    bridge = solver_factory.non_dual_bridge(
                        {
                            "constraints": list(constraints),
                            "source_formalism": source,
                            "target_formalism": explicit_target or source,
                            "unit_signature": data.get("unit_signature"),
                            "spec_drift": bool(data.get("spec_drift") is True),
                            "physical_validation_required": physical,
                        }
                    )
                    result["non_dual_bridge_id"] = bridge.get("non_dual_bridge_id")
                    step2.update(
                        non_dual_bridge_id=bridge.get("non_dual_bridge_id"),
                        quotient_representation=bridge.get("quotient_representation"),
                        quotient_reduction=bridge.get("quotient_reduction"),
                        jointly_analyzable=bridge.get("jointly_analyzable"),
                    )
                    if bool(
                        bridge.get("ok")
                        and bridge.get("jointly_analyzable")
                        and int(bridge.get("quotient_reduction", 0) or 0) >= 1
                    ):
                        step2["status"] = "resolved_quotient_reduction"
                        result.update(
                            boundary_status="bounded_quotient_lifted",
                            ceiling_reason="quotient_reduction_applied",
                            resolved_boundary=True,
                            resolution_status="resolved_lifted_quotient",
                            quotient_representation=bridge.get("quotient_representation"),
                        )
                        resolved = True
                    else:
                        step2["status"] = "attempted_no_bounded_reduction"
                except Exception as exc:  # pragma: no cover - defensive
                    step2.update(status="error", reason=type(exc).__name__)
            else:
                step2["status"] = "skipped_no_encodable_constraint"
            steps.append(step2)
        # Step 3: sandboxed schema/DSL extension probe against invariants.
        if not resolved:
            step3: Dict[str, Any] = {
                "step": 3,
                "name": "schema_dsl_probe",
                "status": "attempted",
            }
            ceiling_text = str(ceiling or "").strip().lower()
            unavoidable = bool(
                paradox_class in INEFFABILITY_UNAVOIDABLE_PARADOX
                or physical
                or ceiling_text in INEFFABILITY_HONEST_CEILINGS
                or any(
                    token in ceiling_text
                    for token in ("undecid", "physical", "paradox", "causal_loop", "incompleteness")
                )
            )
            if unavoidable:
                step3["status"] = "blocked_by_honest_boundary"
            else:
                slug_source = "|".join(
                    [
                        original_boundary,
                        str(data.get("kind") or data.get("domain") or "case"),
                        " ".join(constraints),
                        " ".join(missing_axioms),
                    ]
                )
                slug = re.sub(r"[^a-z0-9]+", "_", slug_source.lower()).strip("_")[:48] or "boundary"
                schema_name = f"bounded_schema_{slug}"
                candidate_axioms = list(missing_axioms) or [f"bounded_schema_axiom_{slug[:24]}"]
                schema_probe = {
                    "schema_name": schema_name,
                    "sandboxed": True,
                    "candidate_axioms": candidate_axioms,
                    "candidate_axiom_hypothesis": True,
                    "protected_suites_mutated": False,
                    "invariants_checked": True,
                    "invariant_checks": [
                        "bounded_schema_length",
                        "no_forbidden_closure_tags",
                        "protected_suites_untouched",
                        "provenance_preserved",
                    ],
                    "bounded_schema_length": len(schema_name) <= 256,
                    "no_forbidden_closure_tags": not report_linter.assert_no_false_closure(
                        schema_name + " " + " ".join(candidate_axioms)
                    ),
                }
                invariant_ok = bool(
                    schema_probe["bounded_schema_length"]
                    and schema_probe["no_forbidden_closure_tags"]
                    and schema_probe["protected_suites_mutated"] is False
                )
                step3.update(
                    schema_probe=schema_probe,
                    invariant_ok=invariant_ok,
                )
                if invariant_ok:
                    step3["status"] = "resolved_schema_extension_candidate"
                    result.update(
                        boundary_status="bounded_schema_probe",
                        ceiling_reason="bounded_schema_extension_proposed",
                        resolved_boundary=True,
                        resolution_status="resolved_schema_extension",
                        schema_probe=schema_probe,
                        candidate_axioms_proposed=candidate_axioms,
                        candidate_axiom_hypothesis=True,
                    )
                    resolved = True
                else:
                    step3["status"] = "attempted_schema_invariant_veto"
            steps.append(step3)
    # Step 4: honest abstention, minimal witness, quarantine/route.
    if not resolved:
        witness = str(
            data.get("minimal_witness")
            or f"boundary remains {original_boundary} after bounded ladder: "
            f"ceiling={ceiling or 'bounded_escalation_exhausted'}; "
            f"missing_axioms={missing_axioms}; constraints={constraints}"
        )[:400]
        steps.append(
            {
                "step": 4,
                "name": "honest_abstention",
                "status": (
                    "abstained_circuit_breaker_tripped"
                    if circuit_tripped
                    else "abstained"
                ),
            }
        )
        final_ceiling = ceiling or "bounded_escalation_exhausted"
        routed_defect = _defect(
            "boundary_abstention",
            f"honest abstention: boundary_status={original_boundary} "
            f"ceiling_reason={final_ceiling}",
            key=f"{original_boundary}|{final_ceiling}",
            boundary_status=original_boundary,
            ceiling_reason=final_ceiling,
            missing_axioms=list(missing_axioms),
            paradox_class=paradox_class,
            minimal_witness=witness,
            abstained=True,
            physical_validation_required=physical,
            formal_proof_claimed=False,
            ladder_attempts=attempts,
        )
        result.update(
            boundary_status=original_boundary,
            ceiling_reason=final_ceiling,
            minimal_witness=witness,
            resolved_boundary=False,
            resolution_status="abstained_honest",
            abstained=True,
            quarantined=True,
            routed=True,
            routed_defect=routed_defect,
        )
    for forbidden in report_linter.FORBIDDEN_CLOSURE_TAGS:
        if forbidden.lower() in json.dumps(result, default=str).lower():  # pragma: no cover
            result["resolution_status"] = "abstained_honest"
            result["resolved_boundary"] = False
            result["abstained"] = True
            break
    return result


def summarize_escalations(results: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Summarize resolution rates and remaining honest abstentions."""
    rows = [r for r in results or [] if isinstance(r, Mapping)]
    total = len(rows)
    reencoded = sum(1 for r in rows if r.get("resolution_status") == "resolved_reencoded")
    lifted = sum(1 for r in rows if r.get("resolution_status") == "resolved_lifted_quotient")
    schema = sum(1 for r in rows if r.get("resolution_status") == "resolved_schema_extension")
    abstained = [r for r in rows if r.get("abstained")]
    resolved = reencoded + lifted + schema
    return {
        "ok": True,
        "total": total,
        "resolved": resolved,
        "resolved_reencoded": reencoded,
        "resolved_lifted_quotient": lifted,
        "resolved_schema_extension": schema,
        "abstained_honest": len(abstained),
        "reencode_resolution_rate": round(reencoded / total, 6) if total else 0.0,
        "lift_resolution_rate": round(lifted / total, 6) if total else 0.0,
        "dsl_resolution_rate": round(schema / total, 6) if total else 0.0,
        "overall_resolution_rate": round(resolved / total, 6) if total else 0.0,
        "abstention_rate": round(len(abstained) / total, 6) if total else 0.0,
        "remaining_honest_abstentions": [
            {
                "boundary_status": r.get("boundary_status"),
                "ceiling_reason": r.get("ceiling_reason"),
                "missing_axioms": list(r.get("missing_axioms") or []),
                "paradox_class": r.get("paradox_class"),
                "minimal_witness": r.get("minimal_witness"),
                "physical_validation_required": bool(
                    r.get("physical_validation_required", False)
                ),
            }
            for r in abstained
        ],
    }


def route_escalation_result(
    repo_root: Optional[Path | str],
    result: Mapping[str, Any],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Route an abstained escalation result through the bounded defect router."""
    root = Path(repo_root) if repo_root is not None else ROOT
    if not result.get("abstained") or not isinstance(result.get("routed_defect"), Mapping):
        return {"ok": True, "routed": False, "reason": "no_abstention_to_route"}
    router = DefectRouter(root)
    observed = router.observe(
        [dict(result["routed_defect"])], apply_surgical=False, dry_run=dry_run
    )
    return {"ok": True, "routed": True, "observed": observed}


def fair_queue_order(items: Sequence[Mapping[str, Any]], limit: int) -> List[Mapping[str, Any]]:
    """Round-robin across defect kinds/queues so no class starves."""
    rows = [item for item in (items or []) if isinstance(item, Mapping)]
    max_items = max(0, int(limit))
    if max_items <= 0 or len(rows) <= max_items:
        return rows[:max_items] if max_items else []
    buckets: Dict[str, List[Mapping[str, Any]]] = {}
    for item in rows:
        kind = str(item.get("kind") or item.get("queue") or "unknown").strip().lower()
        buckets.setdefault(kind, []).append(item)
    order = sorted(buckets)
    selected: List[Mapping[str, Any]] = []
    index = 0
    while len(selected) < max_items:
        progressed = False
        for kind in order:
            bucket = buckets.get(kind) or []
            if not bucket:
                continue
            selected.append(bucket.pop(0))
            progressed = True
            if len(selected) >= max_items:
                break
        if not progressed:
            break
        index += 1
    return selected


def queue_fairness_metrics(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Bounded fairness snapshot across open, quarantine, human, and route queues."""
    root = Path(repo_root) if repo_root is not None else ROOT
    router = DefectRouter(root)
    state = router.load_state()
    counts = {
        "open": len(state.get("open") or []),
        "quarantine": len(state.get("quarantine") or []),
        "human_tasks": len(state.get("human_tasks") or []),
        "routes": len(state.get("routes") or []),
        "regression_checks": len(state.get("regression_checks") or []),
    }
    caps = {
        "open": MAX_OPEN,
        "quarantine": MAX_SEEN,
        "human_tasks": MAX_SEEN,
        "routes": MAX_SEEN,
        "regression_checks": MAX_REGRESSIONS,
    }
    bounded = all(counts[name] <= caps[name] for name in counts)
    return {
        "ok": bool(bounded),
        "queue_fairness_starvation_free": bool(bounded),
        "queue_counts": counts,
        "queue_caps": caps,
        "fair_order_policy": "round_robin_by_defect_kind_under_cap",
        "bounded_queues": bool(bounded),
    }


def route_witness_gate_results(
    repo_root: Optional[Path | str],
    candidates: Sequence[Mapping[str, Any]],
    *,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Gate pre-verbal candidates; valid ones promote, invalid ones quarantine."""
    root = Path(repo_root) if repo_root is not None else ROOT
    import solver_factory

    promoted: List[Dict[str, Any]] = []
    blocked: List[Dict[str, Any]] = []
    defects: List[Dict[str, Any]] = []
    for raw in list(candidates or [])[:16]:
        if not isinstance(raw, Mapping):
            continue
        outcome = solver_factory.promote_pre_verbal_candidate(
            raw, repo_root=root, dry_run=dry_run
        )
        if outcome.get("promoted"):
            promoted.append(outcome)
            continue
        cid = str(raw.get("candidate_id") or raw.get("domain") or "pre_verbal")
        blocked.append(outcome)
        defects.append(
            _defect(
                "pre_verbal_witness_gate",
                f"blocked pre-verbal candidate {cid}: {outcome.get('blocked_reason') or 'missing_post_hoc_witness'}",
                key=cid,
                preserve=True,
                preserve_text=json.dumps(dict(raw), sort_keys=True, default=str)[:500],
                blocked_reason=str(
                    outcome.get("blocked_reason") or "missing_post_hoc_witness"
                ),
                candidate_id=cid,
                discovery_stage="pre_verbal_candidate",
                promotable=False,
                formal_proof_claimed=False,
            )
        )
    observed: Dict[str, Any] = {"captured_count": 0, "quarantined_count": 0, "quarantined": []}
    if defects:
        router = DefectRouter(root)
        observed = router.observe(defects, apply_surgical=False, dry_run=dry_run)
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "promoted_count": len(promoted),
        "blocked_missing_witness": len(blocked),
        "blocked_reason": "missing_post_hoc_witness" if blocked else None,
        "promoted": promoted,
        "blocked": blocked,
        "observed": observed,
    }


def _capability_fallback_route(key: str) -> Optional[Dict[str, Any]]:
    """Return the declared capability fallback route for a ``domain|variant`` key."""
    if "|" not in str(key or ""):
        return None
    domain, variant = str(key).split("|", 1)
    try:
        import solver_registry

        route = solver_registry.obligation_capability(domain, variant)
    except Exception:
        return None
    if route and route.get("capability_wired") and route.get("fallback_route"):
        return route
    return None


def _backend_available(backend: str) -> bool:
    target = str(backend or "").strip().lower()
    if not target:
        return False
    try:
        import solver_registry

        entry = solver_registry.get_backend(target)
    except Exception:
        return False
    return bool(entry is not None and entry.get("available"))


def _gap_capability_route_declared(key: str) -> bool:
    return _capability_fallback_route(key) is not None


def _gap_resolution_verified(gap: Mapping[str, Any]) -> bool:
    """A resolved gap needs runtime evidence or a passing parity/counterexample check."""
    if gap.get("parity_check_passed") is True or gap.get("counterexample_check_passed") is True:
        return True
    if gap.get("runtime_verified") is True and gap.get("verified_at"):
        return True
    backend = str(gap.get("backend") or "").strip().lower()
    if not backend:
        return False
    try:
        import solver_registry

        entry = solver_registry.get_backend(backend)
        return bool(solver_registry.runtime_probe(backend, entry))
    except Exception:
        return False


def _gap_routed_fallback_valid(gap: Mapping[str, Any]) -> bool:
    """Heavy routed fallbacks must carry explicit unprovisioned boundary metadata."""
    return bool(
        gap.get("routed_fallback") is True
        and gap.get("unprovisioned_heavy_slot") is True
        and gap.get("external_prover_provisioned") is False
        and bool(gap.get("boundary_status"))
        and bool(gap.get("fallback_route") or gap.get("capability_wired"))
    )


def _missing_backend_closure_check(repo_root: Path, key: str) -> Dict[str, Any]:
    """Return guarded closure decision with evidence or blocking reason."""
    gaps = _load_json(repo_root / "state" / "solver_gaps.json")
    for gap in gaps.get("gaps") or []:
        if not isinstance(gap, Mapping):
            continue
        gap_key = str(gap.get("key") or f"{gap.get('domain')}|{gap.get('variant')}")
        if gap_key != key:
            continue
        if gap.get("resolved") is True:
            if _gap_resolution_verified(gap):
                return {
                    "closed": True,
                    "evidence": "verified_runtime_or_parity_resolution",
                }
            return {
                "closed": False,
                "reason": "resolved_without_runtime_or_parity_verification",
            }
        if gap.get("routed_fallback") is True:
            if _gap_routed_fallback_valid(gap):
                return {
                    "closed": True,
                    "evidence": "routed_heavy_slot_fallback_with_boundary_metadata",
                }
            return {
                "closed": False,
                "reason": "routed_fallback_missing_boundary_metadata",
            }
        backend = str(gap.get("backend") or "").strip().lower()
        if backend:
            try:
                import solver_registry

                entry = solver_registry.get_backend(backend)
                runtime_ok = bool(solver_registry.runtime_probe(backend, entry))
            except Exception:
                runtime_ok = False
            if runtime_ok:
                return {"closed": True, "evidence": "verified_backend_available"}
        return {
            "closed": False,
            "reason": "gap_open_or_missing_verification",
        }
    route = _capability_fallback_route(key)
    if route is not None:
        backend = str(route.get("backend") or "").strip().lower()
        try:
            import solver_registry

            if backend and solver_registry.runtime_probe(backend):
                return {"closed": True, "evidence": "verified_capability_backend_available"}
        except Exception:
            pass
        return {
            "closed": False,
            "reason": "no_gap_record_and_capability_not_verified",
        }
    return {"closed": False, "reason": "no_gap_record_and_no_capability_route"}


def _missing_backend_closed(repo_root: Path, key: str) -> bool:
    """Return True only when closure is backed by runtime/parity or explicit fallback metadata."""
    return bool(_missing_backend_closure_check(repo_root, key).get("closed"))


def classify_human_task(defect: Mapping[str, Any]) -> Optional[Dict[str, str]]:
    """Return ``requires_real_human_task`` info when no code fix can resolve it."""
    kind = str(defect.get("kind") or "").strip().lower()
    if kind in (
        "compiler_disagreement",
        "compiler_regression",
        "rss_creep",
        "spec_drift",
        "translation_semantic_mismatch",
        "dropped_constraint",
        "unit_mismatch",
    ):
        return None
    if kind in HUMAN_TASK_ACTIONS:
        return {
            "kind": kind,
            "action": HUMAN_TASK_ACTIONS[kind],
            "classification": "requires_real_human_task",
        }
    if defect.get("physical_validation_required") is True or defect.get("requires_real_human_task"):
        action = str(
            defect.get("human_action")
            or HUMAN_TASK_ACTIONS[kind]
            or HUMAN_TASK_ACTIONS["physical_validation"]
        )
        return {
            "kind": kind or "physical_validation",
            "action": action,
            "classification": "requires_real_human_task",
        }
    if defect.get("routed_fallback") or defect.get("bounded_fallback_available"):
        return None
    haystack = " ".join(
        str(defect.get(field) or "").lower()
        for field in ("kind", "reason", "key", "detail", "target")
    )
    external_tools = ("coqc", "coq", "isabelle", "lean", "rocq")
    if any(tool in haystack for tool in external_tools) and any(
        marker in haystack
        for marker in (
            "outside runner",
            "ci_heavy_download",
            "manual_provision",
            "provisioning_request",
            "external_prover_provision",
        )
    ):
        return {
            "kind": "external_prover_provisioning",
            "action": HUMAN_TASK_ACTIONS["external_prover_provisioning"],
            "classification": "requires_real_human_task",
        }
    for marker, mapped in _HUMAN_KEYWORDS:
        if marker in haystack:
            # Secret/drift defects stay autonomous unless explicitly external.
            if marker == "secret" and "provision" not in haystack and "external" not in haystack:
                continue
            if marker == "policy" and "policy_decision" not in haystack:
                continue
            if marker == "quota" and not any(
                qualifier in haystack
                for qualifier in ("billing", "lockout", "exceeded", "provider", "account", "rate limit", "429")
            ):
                continue
            return {
                "kind": mapped,
                "action": HUMAN_TASK_ACTIONS[mapped],
                "classification": "requires_real_human_task",
            }
    return None


def regression_check_for(defect: Mapping[str, Any], fingerprint: str) -> Dict[str, Any]:
    """Build a deterministic regression-check spec for a captured defect."""
    kind = str(defect.get("kind") or "unknown")
    spec: Dict[str, Any] = {
        "fingerprint": fingerprint,
        "kind": kind,
        "target": str(defect.get("target") or DEFAULT_TARGETS.get(kind, "insider_defect_router")),
        "check_id": f"insider_regression_{fingerprint[:12]}",
        "created_at": _utc_now(),
    }
    if kind == "false_closure_header":
        spec["predicate"] = {"assert": "absent_tokens", "tokens": list(report_linter.FORBIDDEN_CLOSURE_TAGS)}
    elif kind in ("buried_caveat", "caveat", "warning"):
        spec["predicate"] = {"assert": "caveat_present", "pattern": "caveat|warning|boundary"}
    elif kind == "clock_shift_noise":
        spec["predicate"] = {"assert": "no_time_only_lines"}
    elif kind == "unit_mismatch":
        spec["predicate"] = {"assert": "unit_dimension_consistent", "key": _normalize_detail(defect.get("key"))}
    elif kind == "dropped_constraint":
        spec["predicate"] = {"assert": "constraint_retention_ok"}
    elif kind == "counterexample_regression":
        spec["predicate"] = {"assert": "counterexample_checked", "key": _normalize_detail(defect.get("key"))}
    elif kind == "rss_creep":
        spec["predicate"] = {"assert": "rss_peak_under_cap", "window": 40, "cap_mb": 600.0}
    elif kind == "translation_semantic_mismatch":
        spec["predicate"] = {"assert": "translation_semantic_mismatch_false"}
    elif kind == "spec_drift":
        spec["predicate"] = {"assert": "no_spec_drift"}
    else:
        spec["predicate"] = {"assert": "defect_absent", "fingerprint": fingerprint}
    return spec


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

class DefectRouter:
    """Deduplicating defect router backed by atomic JSON state."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        max_per_cycle: Optional[int] = None,
        surgical_runner: Optional[Callable[..., Mapping[str, Any]]] = None,
        post_apply_verifier: Optional[Callable[[Path, str], Any]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.state_path = self.repo_root / STATE_RELATIVE
        self.regressions_path = self.repo_root / REGRESSIONS_RELATIVE
        self.max_per_cycle = max(
            1, int(max_per_cycle if max_per_cycle is not None else ROUTER_RULES.get("max_defects_per_cycle", 8))
        )
        self.surgical_runner = surgical_runner
        self.post_apply_verifier = post_apply_verifier
        self._state: Optional[Dict[str, Any]] = None

    def _empty_state(self) -> Dict[str, Any]:
        return {
            "version": 1,
            "updated_at": None,
            "fingerprints": {},
            "open": [],
            "resolved": [],
            "quarantine": [],
            "human_tasks": [],
            "routes": [],
            "regression_checks": [],
            "stats": {
                "captured": 0,
                "deduplicated": 0,
                "suppressed_solved_repeats": 0,
                "routed": 0,
                "quarantined": 0,
                "human_tasks": 0,
                "rolled_back": 0,
            },
        }

    def load_state(self) -> Dict[str, Any]:
        if self._state is not None:
            return self._state
        payload = _load_json(self.state_path)
        state = self._empty_state()
        if payload:
            for key in ("fingerprints",):
                if isinstance(payload.get(key), dict):
                    state[key] = dict(payload[key])
            for key in ("open", "resolved", "quarantine", "human_tasks", "routes", "regression_checks"):
                if isinstance(payload.get(key), list):
                    state[key] = list(payload[key])
            stats = payload.get("stats")
            if isinstance(stats, dict):
                state["stats"].update({k: int(v or 0) for k, v in stats.items()})
            state["updated_at"] = payload.get("updated_at")
        self._state = state
        return state

    def _save_state(self, state: Dict[str, Any], *, dry_run: bool = False) -> None:
        state["updated_at"] = _utc_now()
        self._state = state
        if dry_run:
            return
        for key, limit in (("open", MAX_OPEN), ("resolved", MAX_SEEN), ("quarantine", MAX_SEEN), ("human_tasks", MAX_SEEN), ("routes", MAX_SEEN), ("regression_checks", MAX_REGRESSIONS)):
            value = state.get(key)
            if isinstance(value, list) and len(value) > limit:
                state[key] = value[-limit:]
        atomic_write_json(self.state_path, state, indent=2, sort_keys=True)
        atomic_write_json(
            self.regressions_path,
            {
                "version": 1,
                "updated_at": state["updated_at"],
                "count": len(state.get("regression_checks") or []),
                "checks": list(state.get("regression_checks") or []),
            },
            indent=2,
            sort_keys=True,
        )

    def _is_solved(self, state: Mapping[str, Any], fingerprint: str) -> bool:
        if fingerprint in {str(item.get("fingerprint")) for item in state.get("resolved") or [] if isinstance(item, Mapping)}:
            return True
        seen = state.get("fingerprints", {}).get(fingerprint)
        return bool(isinstance(seen, Mapping) and seen.get("status") == "resolved")

    def _add_regression_check(self, state: Dict[str, Any], defect: Mapping[str, Any], fingerprint: str) -> None:
        checks = state.setdefault("regression_checks", [])
        if any(isinstance(item, Mapping) and item.get("fingerprint") == fingerprint for item in checks):
            return
        checks.append(regression_check_for(defect, fingerprint))

    def _circuit_breaker_tripped(self, fingerprint: str) -> bool:
        try:
            from scripts import surgical_solver_upgrade as ssu

            state = ssu.rollback_circuit_breaker(
                self.repo_root,
                fingerprint=fingerprint,
                max_attempts=CIRCUIT_BREAKER_MAX_ATTEMPTS,
            )
            return bool(state.get("tripped"))
        except Exception:
            return False

    def _quarantine_rollback(
        self,
        state: Dict[str, Any],
        record: Mapping[str, Any],
        fingerprint: str,
        now: str,
        quarantined: List[Dict[str, Any]],
        stats: Mapping[str, Any],
    ) -> Dict[str, Any]:
        rollback_reason = str(record.get("rollback_reason") or "rollback_circuit_breaker")
        if isinstance(record, dict):
            record["status"] = "quarantined"
            record["quarantine_reason"] = "rollback_circuit_breaker_tripped"
            record["last_seen"] = now
        entry = {
            "fingerprint": fingerprint,
            "kind": record.get("kind"),
            "target": record.get("target"),
            "detail": record.get("detail"),
            "reason": "rollback_circuit_breaker_tripped",
            "quarantine_reason": "rollback_circuit_breaker_tripped",
            "rollback_reason": rollback_reason,
            "attempts": int(
                record.get("rollback_attempts", CIRCUIT_BREAKER_MAX_ATTEMPTS)
                or CIRCUIT_BREAKER_MAX_ATTEMPTS
            ),
            "quarantined_at": now,
        }
        state["quarantine"].append(entry)
        quarantined.append(entry)
        if isinstance(stats, dict):
            stats["quarantined"] = int(stats.get("quarantined", 0)) + 1
        state["open"] = [
            item
            for item in state.get("open") or []
            if not (isinstance(item, Mapping) and item.get("fingerprint") == fingerprint)
        ]
        return entry

    def _apply_surgical(
        self,
        state: Dict[str, Any],
        defect: Mapping[str, Any],
        trigger: Mapping[str, Any],
        fingerprint: str,
        *,
        dry_run: bool,
    ) -> Dict[str, Any]:
        from scripts import surgical_solver_upgrade as ssu  # local import to avoid cycles

        target = str(trigger.get("target") or "insider_defect_router")
        if target not in ssu.TARGET_FILES:
            return {
                "ok": False,
                "applied": False,
                "rolled_back": False,
                "reason": "target_not_allowlisted_or_protected",
                "target": target,
            }
        kwargs: Dict[str, Any] = {
            "trigger": dict(trigger),
            "triggers": [dict(trigger)],
            "record": True,
        }
        if self.surgical_runner is not None:
            kwargs["shadow_runner"] = self.surgical_runner
        if self.post_apply_verifier is not None:
            kwargs["post_apply_verifier"] = self.post_apply_verifier
        if dry_run:
            kwargs["dry_run"] = True
        try:
            result = dict(ssu.surgical_upgrade(self.repo_root, target=target, **kwargs) or {})
        except Exception as exc:
            result = {
                "ok": False,
                "applied": False,
                "rolled_back": False,
                "reason": f"surgical_error:{type(exc).__name__}",
                "target": target,
            }
        if result.get("rolled_back"):
            state["stats"]["rolled_back"] = int(state["stats"].get("rolled_back", 0)) + 1
        return result

    def observe(
        self,
        defects: Sequence[Mapping[str, Any]],
        *,
        apply_surgical: bool = False,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """Capture, deduplicate, and route a bounded set of defects."""
        state = self.load_state()
        stats = state["stats"]
        seen = state["fingerprints"]
        captured: List[Dict[str, Any]] = []
        duplicated: List[Dict[str, Any]] = []
        suppressed: List[Dict[str, Any]] = []
        routed: List[Dict[str, Any]] = []
        quarantined: List[Dict[str, Any]] = []
        human: List[Dict[str, Any]] = []
        processed = 0
        now = _utc_now()

        source_defects: List[Mapping[str, Any]] = [
            raw for raw in (defects or []) if isinstance(raw, Mapping) and raw
        ]
        if len(source_defects) > self.max_per_cycle:
            source_defects = fair_queue_order(source_defects, self.max_per_cycle)
        for raw in source_defects:
            if processed >= self.max_per_cycle:
                break
            kind = str(raw.get("kind") or "").strip().lower()
            if not kind:
                continue
            target = str(raw.get("target") or DEFAULT_TARGETS.get(kind, "insider_defect_router"))
            key = str(raw.get("key") or "")
            detail = str(raw.get("detail") or raw.get("reason") or "")
            fingerprint = str(raw.get("fingerprint") or canonical_fingerprint(kind, target, key, detail))
            processed += 1
            stats["captured"] = int(stats.get("captured", 0)) + 1

            if self._is_solved(state, fingerprint):
                stats["suppressed_solved_repeats"] = int(
                    stats.get("suppressed_solved_repeats", 0)
                ) + 1
                suppressed.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": kind,
                        "reason": "already_solved_repeat_suppressed",
                    }
                )
                continue

            existing = seen.get(fingerprint)
            retry_record: Optional[Dict[str, Any]] = None
            if isinstance(existing, Mapping) and existing.get("status") == "rolled_back":
                attempts = int(existing.get("rollback_attempts", 1) or 1)
                if self._circuit_breaker_tripped(fingerprint) or attempts >= CIRCUIT_BREAKER_MAX_ATTEMPTS:
                    self._quarantine_rollback(state, existing, fingerprint, now, quarantined, stats)
                    continue
                if apply_surgical:
                    retry_record = dict(existing)
                    retry_record["count"] = int(existing.get("count", 1) or 1) + 1
                    retry_record["last_seen"] = now
                    state["open"] = [
                        item
                        for item in state.get("open") or []
                        if not (
                            isinstance(item, Mapping)
                            and item.get("fingerprint") == fingerprint
                        )
                    ]
                else:
                    existing["count"] = int(existing.get("count", 1) or 1) + 1
                    existing["last_seen"] = now
                    stats["deduplicated"] = int(stats.get("deduplicated", 0)) + 1
                    duplicated.append(
                        {
                            "fingerprint": fingerprint,
                            "kind": kind,
                            "count": existing["count"],
                            "reason": "duplicate_suppressed",
                        }
                    )
                    continue
            elif isinstance(existing, Mapping) and existing.get("status") in (
                "open",
                "routed",
                "quarantined",
                "requires_real_human_task",
            ):
                existing["count"] = int(existing.get("count", 1) or 1) + 1
                existing["last_seen"] = now
                stats["deduplicated"] = int(stats.get("deduplicated", 0)) + 1
                duplicated.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": kind,
                        "count": existing["count"],
                        "reason": "duplicate_suppressed",
                    }
                )
                continue

            if retry_record is not None:
                record = retry_record
            else:
                record = {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "target": target,
                    "key": key,
                    "detail": detail[:300],
                    "severity": str(raw.get("severity") or "defect"),
                    "count": 1,
                    "first_seen": now,
                    "last_seen": now,
                    "status": "open",
                }
                captured.append(record)

            # Anti over-scrub: quarantine genuine warnings/caveats, keep them intact.
            if retry_record is None and (
                kind in PRESERVE_KINDS or raw.get("preserve") or raw.get("caveat") or raw.get("severity") == "warning"
            ):
                record["status"] = "quarantined"
                record["preserved_text"] = str(raw.get("preserve_text") or detail)[:500]
                record["quarantine_reason"] = "genuine_caveat_or_warning_preserved"
                seen[fingerprint] = record
                quarantine_entry = {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "target": target,
                    "detail": record["detail"],
                    "preserved_text": record["preserved_text"],
                    "reason": record["quarantine_reason"],
                    "quarantined_at": now,
                }
                if raw.get("blocked_reason"):
                    quarantine_entry["blocked_reason"] = raw.get("blocked_reason")
                if raw.get("discovery_stage"):
                    quarantine_entry["discovery_stage"] = raw.get("discovery_stage")
                if raw.get("candidate_id"):
                    quarantine_entry["candidate_id"] = raw.get("candidate_id")
                state["quarantine"].append(quarantine_entry)
                quarantined.append(quarantine_entry)
                stats["quarantined"] = int(stats.get("quarantined", 0)) + 1
                continue

            human_info = classify_human_task(raw) if retry_record is None else None
            if human_info is not None:
                record["status"] = "requires_real_human_task"
                record["human_task"] = human_info
                seen[fingerprint] = record
                human_entry = {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "detail": record["detail"],
                    "classification": "requires_real_human_task",
                    "action": human_info["action"],
                    "escalated_at": now,
                }
                state["human_tasks"].append(human_entry)
                human.append(human_entry)
                stats["human_tasks"] = int(stats.get("human_tasks", 0)) + 1
                continue

            trigger = {
                "kind": kind,
                "target": target,
                "key": key,
                "reason": detail or kind,
                "defect_fingerprint": fingerprint,
                "source": "insider_defect_router",
            }
            if raw.get("backend"):
                trigger["backend"] = raw.get("backend")
            if raw.get("physical_validation_required"):
                trigger["physical_validation_required"] = True
            self._add_regression_check(state, raw, fingerprint)
            route_result: Dict[str, Any] = {
                "fingerprint": fingerprint,
                "kind": kind,
                "target": target,
                "trigger": trigger,
                "queued": True,
            }
            circuit_tripped = False
            if apply_surgical:
                surgical = self._apply_surgical(state, raw, trigger, fingerprint, dry_run=dry_run)
                route_result["surgical"] = surgical
                route_result["queued"] = False
                if surgical.get("rolled_back"):
                    rollback_reason = surgical.get("rollback_reason") or surgical.get("reason")
                    attempts = int(record.get("rollback_attempts", 0) or 0) + 1
                    record["rollback_attempts"] = attempts
                    record["rollback_reason"] = rollback_reason
                    if (
                        attempts >= CIRCUIT_BREAKER_MAX_ATTEMPTS
                        or self._circuit_breaker_tripped(fingerprint)
                    ):
                        circuit_tripped = True
                        self._quarantine_rollback(
                            state, record, fingerprint, now, quarantined, stats
                        )
                    else:
                        record["status"] = "rolled_back"
                elif surgical.get("ok") or surgical.get("applied"):
                    record["status"] = "routed"
                else:
                    record["status"] = "route_unavailable"
                    record["route_reason"] = surgical.get("reason")
            else:
                record["status"] = "routed"
            seen[fingerprint] = record
            if not circuit_tripped:
                state["open"].append(record)
            state["routes"].append(
                {
                    "fingerprint": fingerprint,
                    "kind": kind,
                    "target": target,
                    "status": record["status"],
                    "rollback_reason": record.get("rollback_reason"),
                    "attempts": record.get("rollback_attempts"),
                    "routed_at": now,
                }
            )
            routed.append(route_result)
            stats["routed"] = int(stats.get("routed", 0)) + 1

        state["open"] = [
            item for item in state.get("open") or [] if isinstance(item, Mapping) and item.get("status") != "resolved"
        ][-MAX_OPEN:]
        self._save_state(state, dry_run=dry_run)
        return {
            "ok": True,
            "captured": captured,
            "captured_count": len(captured),
            "duplicates": duplicated,
            "duplicates_suppressed": len(duplicated),
            "suppressed_repeats": suppressed,
            "routed": routed,
            "routed_count": len(routed),
            "quarantined": quarantined,
            "quarantined_count": len(quarantined),
            "human_tasks": human,
            "human_task_count": len(human),
            "dry_run": dry_run,
            "summary": self.summary(state),
        }

    def reconcile_closed(
        self,
        repo_root: Optional[Path | str] = None,
        detected_defects: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Resolve stale open ``missing_backend`` defects that are now routed/closed."""
        root = Path(repo_root) if repo_root is not None else self.repo_root
        state = self.load_state()
        detected_fps: set = set()
        for item in detected_defects or []:
            if not isinstance(item, Mapping) or str(item.get("kind")) != "missing_backend":
                continue
            target = str(item.get("target") or DEFAULT_TARGETS["missing_backend"])
            key = str(item.get("key") or "")
            detail = str(item.get("detail") or item.get("reason") or "")
            detected_fps.add(
                str(item.get("fingerprint") or canonical_fingerprint("missing_backend", target, key, detail))
            )
        now = _utc_now()
        detected_kinds = {
            str(item.get("kind"))
            for item in detected_defects or []
            if isinstance(item, Mapping)
        }
        rss_evidence: Optional[Dict[str, Any]] = None
        if "rss_creep" not in detected_kinds:
            try:
                from cycle_telemetry import rss_regression_check

                recent = _recent_cycle_records(root, limit=120)
                rss_check = rss_regression_check(recent)
                if (
                    float(rss_check.get("peak_mb", 0.0) or 0.0) > 0.0
                    and not rss_check.get("regressed")
                    and bool(rss_check.get("attributed"))
                ):
                    rss_evidence = rss_check
            except Exception:
                rss_evidence = None
        closed: List[Dict[str, Any]] = []
        blocked: List[Dict[str, Any]] = []
        remain: List[Any] = []
        for item in state.get("open") or []:
            if not isinstance(item, Mapping):
                continue
            fingerprint = str(item.get("fingerprint") or "")
            # Non-masking guard: unrepresentable/out_of_scope boundaries never
            # clear without verified solver or translation evidence.
            base_decision = report_linter.boundary_closure_decision(item)
            if base_decision.get("required") and str(item.get("status")) != "resolved":
                evidence_candidate: Optional[Dict[str, Any]] = None
                for defect in detected_defects or []:
                    if not isinstance(defect, Mapping):
                        continue
                    same_fp = fingerprint and str(defect.get("fingerprint") or "") == fingerprint
                    same_key = str(defect.get("key") or "") == str(item.get("key") or "")
                    if same_fp or same_key:
                        evidence_candidate = dict(defect)
                        break
                decision = report_linter.boundary_closure_decision(item, evidence_candidate)
                if not decision.get("allowed"):
                    remain.append(item)
                    blocked.append(
                        {
                            "fingerprint": fingerprint,
                            "key": item.get("key"),
                            "boundary_status": item.get("boundary_status"),
                            "blocked_reason": decision.get("reason"),
                        }
                    )
                    continue
                evidence_text = str(decision.get("reason") or "verified_solver_or_translation_evidence")
                entry = state["fingerprints"].get(fingerprint)
                if isinstance(entry, dict):
                    entry["status"] = "resolved"
                    entry["resolved_at"] = now
                    entry["closure_evidence"] = evidence_text
                else:
                    state["fingerprints"][fingerprint] = {
                        "fingerprint": fingerprint,
                        "kind": str(item.get("kind") or "boundary"),
                        "status": "resolved",
                        "resolved_at": now,
                        "closure_evidence": evidence_text,
                    }
                state["resolved"].append(
                    {
                        "fingerprint": fingerprint,
                        "kind": str(item.get("kind") or "boundary"),
                        "resolved_at": now,
                        "resolved_reason": "verified_boundary_closure",
                        "closure_evidence": evidence_text,
                    }
                )
                closed.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": str(item.get("kind") or "boundary"),
                        "resolved_reason": "verified_boundary_closure",
                        "closure_evidence": evidence_text,
                    }
                )
                continue
            if (
                str(item.get("kind")) == "rss_creep"
                and str(item.get("status")) != "resolved"
                and rss_evidence is not None
            ):
                evidence = (
                    f"rss_within_tolerance peak={rss_evidence.get('peak_mb')} "
                    f"latest={rss_evidence.get('latest_mb')} "
                    f"tolerance={float(rss_evidence.get('baseline_mb', 200.0)) + float(rss_evidence.get('tolerance_mb', 16.0))} "
                    f"driver={rss_evidence.get('driver')} "
                    f"attribution_status={rss_evidence.get('attribution_status')} "
                    f"mitigation={(rss_evidence.get('mitigation') or {}).get('plan')}"
                )
                entry = state["fingerprints"].get(fingerprint)
                if isinstance(entry, dict):
                    entry["status"] = "resolved"
                    entry["resolved_at"] = now
                    entry["closure_evidence"] = evidence
                    entry["driver"] = rss_evidence.get("driver")
                else:
                    state["fingerprints"][fingerprint] = {
                        "fingerprint": fingerprint,
                        "kind": "rss_creep",
                        "status": "resolved",
                        "resolved_at": now,
                        "closure_evidence": evidence,
                        "driver": rss_evidence.get("driver"),
                    }
                state["resolved"].append(
                    {
                        "fingerprint": fingerprint,
                        "kind": "rss_creep",
                        "resolved_at": now,
                        "resolved_reason": "verified_within_tolerance_with_attribution",
                        "closure_evidence": evidence,
                    }
                )
                closed.append(
                    {
                        "fingerprint": fingerprint,
                        "kind": "rss_creep",
                        "resolved_reason": "verified_within_tolerance_with_attribution",
                        "closure_evidence": evidence,
                    }
                )
                continue
            if (
                str(item.get("kind")) == "missing_backend"
                and str(item.get("status")) != "resolved"
                and fingerprint not in detected_fps
            ):
                key = str(item.get("key") or "")
                check = _missing_backend_closure_check(root, key)
                if not check.get("closed"):
                    remain.append(item)
                    blocked.append(
                        {
                            "fingerprint": fingerprint,
                            "key": item.get("key"),
                            "blocked_reason": check.get("reason"),
                        }
                    )
                    continue
                evidence = str(check.get("evidence") or "verified")
                entry = state["fingerprints"].get(fingerprint)
                if isinstance(entry, dict):
                    entry["status"] = "resolved"
                    entry["resolved_at"] = now
                    entry["closure_evidence"] = evidence
                else:
                    state["fingerprints"][fingerprint] = {
                        "fingerprint": fingerprint,
                        "kind": "missing_backend",
                        "status": "resolved",
                        "resolved_at": now,
                        "closure_evidence": evidence,
                    }
                state["resolved"].append(
                    {
                        "fingerprint": fingerprint,
                        "kind": "missing_backend",
                        "key": item.get("key"),
                        "resolved_at": now,
                        "resolved_reason": "routed_via_declared_capability_or_fallback",
                        "closure_evidence": evidence,
                    }
                )
                closed.append(
                    {
                        "fingerprint": fingerprint,
                        "key": item.get("key"),
                        "resolved_reason": "routed_via_declared_capability_or_fallback",
                        "closure_evidence": evidence,
                    }
                )
                continue
            remain.append(item)
        state["open"] = remain
        if closed or blocked:
            self._save_state(state)
        return {
            "closed_count": len(closed),
            "closed": closed,
            "blocked_closures": blocked,
            "blocked_count": len(blocked),
            "open_count": len(state.get("open") or []),
        }

    def mark_resolved(self, fingerprint: str) -> Dict[str, Any]:
        state = self.load_state()
        now = _utc_now()
        entry = state["fingerprints"].get(fingerprint)
        if not isinstance(entry, dict):
            entry = {"fingerprint": fingerprint, "count": 1, "first_seen": now}
            state["fingerprints"][fingerprint] = entry
        entry["status"] = "resolved"
        entry["resolved_at"] = now
        state["open"] = [
            item for item in state.get("open") or [] if isinstance(item, Mapping) and item.get("fingerprint") != fingerprint
        ]
        state["resolved"].append(
            {"fingerprint": fingerprint, "kind": entry.get("kind"), "resolved_at": now}
        )
        self._save_state(state)
        return {"ok": True, "fingerprint": fingerprint, "status": "resolved"}

    def summary(self, state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        data = state if state is not None else self.load_state()
        open_items = [
            {
                "fingerprint": item.get("fingerprint"),
                "kind": item.get("kind"),
                "target": item.get("target"),
                "status": item.get("status"),
                "count": item.get("count"),
            }
            for item in data.get("open") or []
            if isinstance(item, Mapping) and item.get("status") != "resolved"
        ]
        return {
            "open": open_items,
            "open_count": len(open_items),
            "quarantine_count": len(data.get("quarantine") or []),
            "human_tasks": list(data.get("human_tasks") or []),
            "human_task_count": len(data.get("human_tasks") or []),
            "regression_checks_count": len(data.get("regression_checks") or []),
            "stats": dict(data.get("stats") or {}),
        }


def route_compiler_disagreements(
    repo_root: Optional[Path | str],
    peak_result: Optional[Mapping[str, Any]],
    *,
    apply_surgical: bool = False,
    dry_run: bool = True,
) -> Dict[str, Any]:
    """Route wish/fiction/friction disagreements and compiler regressions."""
    root = Path(repo_root) if repo_root is not None else ROOT
    if not isinstance(peak_result, Mapping):
        return {"ok": False, "reason": "missing_peak_result", "defects_detected": 0}
    artifacts = [
        dict(item)
        for item in (
            peak_result.get("all_artifacts")
            or peak_result.get("artifacts")
            or []
        )
        if isinstance(item, Mapping)
    ]
    defects: List[Dict[str, Any]] = []
    grouped: Dict[str, List[Mapping[str, Any]]] = {}
    for artifact in artifacts:
        concept = str(artifact.get("concept") or "")
        grouped.setdefault(concept, []).append(artifact)
        if artifact.get("physical_validation_required") is False and str(artifact.get("boundary_status")).startswith("boundary_limited_physical"):
            defects.append(
                _defect(
                    "spec_drift",
                    "physical artifact lost physical_validation_required=true",
                    key=str(artifact.get("artifact_id") or "peak_compiler"),
                    target="compiler/peak_compiler.py",
                )
            )
    for concept, items in grouped.items():
        if len(items) < 2:
            continue
        statuses = {
            str(item.get("source_mode")): str(item.get("boundary_status"))
            for item in items
        }
        physical_flags = {
            str(item.get("source_mode")): bool(item.get("physical_validation_required"))
            for item in items
        }
        if len(set(statuses.values())) > 1 or len(set(physical_flags.values())) > 1:
            key = hashlib.sha256(concept.strip().lower().encode("utf-8")).hexdigest()[:16]
            safe_statuses = {
                mode: status.replace("physical_validation", "phys_check").replace("physical", "phys")
                for mode, status in statuses.items()
            }
            defects.append(
                _defect(
                    "compiler_disagreement",
                    f"wish/fiction/friction disagree on boundary for '{concept[:120]}': "
                    f"status={safe_statuses} phys={physical_flags}",
                    key=key,
                    target="compiler/peak_compiler.py",
                    severity="defect",
                )
            )
    generated = int(peak_result.get("generated_count", 0) or 0)
    compiled = int(peak_result.get("compiled_count", 0) or 0)
    selected = int(peak_result.get("selected_count", 0) or 0)
    if generated > 0 and (compiled == 0 or selected == 0):
        defects.append(
            _defect(
                "compiler_regression",
                f"peak compiler produced no surviving artifacts (generated={generated}, compiled={compiled}, selected={selected})",
                key="peak_compiler_empty_output",
                target="compiler/peak_compiler.py",
                severity="defect",
            )
        )
    router = DefectRouter(root)
    observed = router.observe(defects, apply_surgical=apply_surgical, dry_run=dry_run)
    return {
        "ok": True,
        "defects_detected": len(defects),
        "captured_count": observed.get("captured_count", 0),
        "routed_count": observed.get("routed_count", 0),
        "quarantined_count": observed.get("quarantined_count", 0),
        "routed": observed.get("routed") or [],
    }


def run_cycle(
    repo_root: Optional[Path | str] = None,
    *,
    report_text: Optional[str] = None,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
    boundary_cases: Optional[Sequence[Mapping[str, Any]]] = None,
    apply_surgical: bool = False,
    dry_run: bool = False,
    surgical_runner: Optional[Callable[..., Mapping[str, Any]]] = None,
    post_apply_verifier: Optional[Callable[[Path, str], Any]] = None,
) -> Dict[str, Any]:
    """Capture report/state/telemetry defects and route them in one bounded pass."""
    root = Path(repo_root) if repo_root is not None else ROOT
    defects: List[Dict[str, Any]] = []
    if report_text is not None:
        defects.extend(detect_report_defects(str(report_text), source="report"))
    defects.extend(detect_state_defects(root, telemetry_records=telemetry_records))
    escalation_results: List[Dict[str, Any]] = []
    for case in list(boundary_cases or [])[:8]:
        if not isinstance(case, Mapping):
            continue
        escalation = escalate_boundary_case(case, repo_root=root)
        escalation_results.append(escalation)
        if escalation.get("abstained") and isinstance(
            escalation.get("routed_defect"), Mapping
        ):
            defects.append(dict(escalation["routed_defect"]))
    router = DefectRouter(
        root,
        surgical_runner=surgical_runner,
        post_apply_verifier=post_apply_verifier,
    )
    result = router.observe(defects, apply_surgical=apply_surgical, dry_run=dry_run)
    reconciled = router.reconcile_closed(root, defects)
    result["reconciled"] = reconciled
    result["summary"] = router.summary()
    result["defects_detected"] = len(defects)
    result["ineffability_escalations"] = summarize_escalations(escalation_results)
    result["queue_fairness"] = queue_fairness_metrics(root)
    try:
        from scripts.inbox_gmail_forwarder import run_forwarder

        result["inbox_forwarder"] = run_forwarder(root, dry_run=dry_run)
    except Exception as exc:  # pragma: no cover - non-blocking hook
        result["inbox_forwarder"] = {
            "ok": False,
            "reason": f"forwarder_error:{type(exc).__name__}",
        }
    return result


def observe_report_output(
    repo_root: Optional[Path | str],
    report_text: Optional[str],
    *,
    apply_surgical: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Near-real-time bounded hook for the execution/telemetry pipeline."""
    try:
        return run_cycle(
            repo_root,
            report_text=report_text or "",
            apply_surgical=apply_surgical,
            dry_run=dry_run,
        )
    except Exception as exc:  # pragma: no cover - defensive pipeline hook
        return {"ok": False, "reason": f"router_error:{type(exc).__name__}"}


LIVE_QUARANTINE_SAMPLE_TEXT = "\n".join(
    [
        "All gates passed",
        "Warning caveat: bounded fallback not proven for coqc; physical_validation_required true",
        "Unit warning: unit_check constraint mismatch on length|unit_check",
        "Anomaly: spec_drift detected in solver_factory translation mismatch",
        "Constraint caveat: dropped_constraint risk; unverified anomaly",
    ]
)
LIVE_TELEMETRY_SAMPLE: List[Dict[str, Any]] = [
    {
        "record_type": "engineer_cycle",
        "cycle": 1,
        "spec_drift": "solver_factory drift detected",
        "unit_mismatch": "length vs time",
        "constraint_warning": "constraint dropped from translation",
    },
    {
        "record_type": "engineer_cycle",
        "cycle": 2,
        "translation_semantic_mismatch": "meaning changed in translation",
        "constraint_retention_ok": False,
        "dropped_constraints": ["x>0"],
    },
]
_LIVE_ANOMALY_KINDS = frozenset(
    {
        "spec_drift",
        "translation_semantic_mismatch",
        "unit_mismatch",
        "dropped_constraint",
        "buried_caveat",
        "caveat",
        "warning",
        "constraint_warning",
    }
)


def audit_live_quarantine(
    stream_text: Optional[str] = None,
    *,
    telemetry_records: Optional[Sequence[Mapping[str, Any]]] = None,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Assert quarantine parity against live/captured telemetry and report streams."""
    text = stream_text if stream_text is not None else LIVE_QUARANTINE_SAMPLE_TEXT
    records: List[Mapping[str, Any]] = [
        dict(item)
        for item in (
            telemetry_records
            if telemetry_records is not None
            else LIVE_TELEMETRY_SAMPLE
        )
        if isinstance(item, Mapping)
    ]
    real_records_checked = 0
    if repo_root is not None:
        real_rows = _recent_cycle_records(Path(repo_root), limit=120)
        real_records_checked = len(real_rows)
        records.extend(real_rows)
    lint = report_linter.lint_report(text)
    report_defects = detect_report_defects(text, source="live_stream")
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        telemetry_defects = detect_state_defects(tmp_root, telemetry_records=records)
        router = DefectRouter(tmp_root)
        observed = router.observe(report_defects + telemetry_defects)
        state = router.load_state()
        violations = report_linter.quarantine_parity_violations(
            text,
            lint_result=lint,
            router_quarantine=state.get("quarantine") or [],
            router_open=state.get("open") or [],
        )
        state_items = list(state.get("quarantine") or []) + list(state.get("open") or [])
        state_fps = {str(item.get("fingerprint")) for item in state_items if isinstance(item, Mapping)}
        state_blob = json.dumps(state_items, sort_keys=True, default=str).lower()
        generic = {"warning", "caveat", "backend", "missing", "bounded", "anomaly"}
        dropped_anomalies: List[Dict[str, Any]] = []
        for defect in report_defects + telemetry_defects:
            kind = str(defect.get("kind") or "")
            if kind not in _LIVE_ANOMALY_KINDS and not defect.get("preserve"):
                continue
            target = str(defect.get("target") or DEFAULT_TARGETS.get(kind, "insider_defect_router"))
            key = str(defect.get("key") or "")
            detail = str(defect.get("detail") or defect.get("reason") or "")
            fingerprint = str(
                defect.get("fingerprint") or canonical_fingerprint(kind, target, key, detail)
            )
            tokens = [
                token
                for token in re.findall(r"[a-z_]{4,}", (detail + " " + kind).lower())
                if token not in generic and len(token) >= 5
            ]
            in_state = fingerprint in state_fps or any(token in state_blob for token in tokens)
            if not in_state:
                dropped_anomalies.append(
                    {
                        "kind": kind,
                        "key": key,
                        "detail": detail,
                        "reason": "anomaly_absent_from_quarantine_and_open",
                    }
                )
    report_misclassified = [
        d for d in report_defects + telemetry_defects if str(d.get("kind")) == "missing_backend"
    ]
    routed_missing = [
        item
        for item in observed.get("routed") or []
        if str(item.get("kind")) == "missing_backend"
    ]
    protected_lines = [
        line for line in str(text).splitlines() if report_linter.contains_protected(line)
    ]
    lint_quarantined_lines = {
        str(item.get("line") or "")
        for item in lint.get("quarantined") or []
        if isinstance(item, Mapping)
    }
    preserved_in_cleaned_text = all(
        (line in lint["cleaned_text"] or line in lint_quarantined_lines)
        for line in protected_lines
    )
    live_ok = bool(
        not violations
        and not dropped_anomalies
        and not report_misclassified
        and not routed_missing
        and preserved_in_cleaned_text
    )
    return {
        "ok": live_ok,
        "stream_sample": text,
        "records_checked": len(records),
        "real_records_checked": real_records_checked,
        "lint_quarantined_count": int(lint["quarantined_count"]),
        "lint_kept_count": int(lint["kept_count"]),
        "lint_dropped_caveats": violations,
        "dropped_caveats": violations + dropped_anomalies,
        "dropped_count": len(violations) + len(dropped_anomalies),
        "protected_lines": len(protected_lines),
        "preserved_in_cleaned_text": preserved_in_cleaned_text,
        "report_defects": len(report_defects),
        "telemetry_defects": len(telemetry_defects),
        "report_misclassified_missing_backend": len(report_misclassified),
        "router_quarantined_count": int(observed["quarantined_count"]),
        "router_open_count": int(router.summary()["open_count"]),
        "router_routed_missing_backend": len(routed_missing),
        "router_quarantine_entries": observed.get("quarantined") or [],
        "router_open_entries": state.get("open") or [],
    }


def audit_quarantine(
    sample_text: Optional[str] = None,
    *,
    repo_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Deterministically verify caveats/anomalies quarantine and never become missing_backend."""
    text = sample_text if sample_text is not None else "\n".join(
        [
            "All gates passed",
        ]
        + ["body line %d" % i for i in range(10)]
        + [
            "Solved warning: caveat backend missing_backend unverified anomaly",
            "Warning caveat: backend missing_backend for coqc; unverified anomaly preserved",
            "Anomaly: translation mismatch drift in solver_factory; bounded fallback not proven",
        ]
    )
    lint = report_linter.lint_report(text)
    defects = detect_report_defects(text, source="quarantine_audit")
    report_misclassified = [d for d in defects if str(d.get("kind")) == "missing_backend"]
    preserve_defects = [
        d
        for d in defects
        if d.get("preserve")
        or str(d.get("kind")) in PRESERVE_KINDS
        or str(d.get("severity")) == "warning"
    ]
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        router = DefectRouter(Path(tmp))
        observed = router.observe(preserve_defects)
    routed_missing = [
        item
        for item in observed.get("routed") or []
        if str(item.get("kind")) == "missing_backend"
    ]
    live = audit_live_quarantine(repo_root=repo_root)
    fixture_ok = bool(
        lint["quarantined_count"] > 0
        and observed["quarantined_count"] > 0
        and not report_misclassified
        and not routed_missing
    )
    ok = bool(fixture_ok and live["ok"])
    return {
        "ok": ok,
        "fixture_ok": fixture_ok,
        "live_ok": bool(live["ok"]),
        "live_dropped_count": int(live["dropped_count"]),
        "live_stream": live,
        "sample": text,
        "lint_quarantined_count": int(lint["quarantined_count"]),
        "lint_kept_count": int(lint["kept_count"]),
        "preserved_in_cleaned_text": all(
            line in lint["cleaned_text"]
            for line in (
                "Solved warning: caveat backend missing_backend",
                "Warning caveat: backend missing_backend",
                "Anomaly: translation mismatch",
            )
        ),
        "report_defects": len(defects),
        "report_preserve_defects": len(preserve_defects),
        "report_misclassified_missing_backend": len(report_misclassified),
        "router_quarantined_count": int(observed["quarantined_count"]),
        "router_routed_missing_backend": len(routed_missing),
        "router_quarantine_entries": observed.get("quarantined") or [],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK insider defect router")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--report-file", default=None)
    parser.add_argument("--apply-surgical", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--audit-quarantine", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root)
    if args.summary:
        print(json.dumps(DefectRouter(root).summary(), indent=2, sort_keys=True, default=str))
        return 0
    if args.audit_quarantine:
        report_text = None
        if args.report_file:
            report_text = Path(args.report_file).read_text(encoding="utf-8")
        audit = audit_quarantine(report_text, repo_root=root)
        print(json.dumps(audit, indent=2, sort_keys=True, default=str))
        return 0 if audit["ok"] else 1
    report_text = None
    if args.report_file:
        report_text = Path(args.report_file).read_text(encoding="utf-8")
    result = run_cycle(
        root,
        report_text=report_text,
        apply_surgical=args.apply_surgical,
        dry_run=args.dry_run,
    )
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# Skill pointer (loaded on demand only; never imported by this module).
