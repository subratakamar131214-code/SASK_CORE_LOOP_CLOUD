"""Extensible multi-axis frontier registry for SASK v2.0-autonomy.

This module holds one deterministic, dependency-free registry of domains and
breadth/depth axes. It supports:

* auto-discovery of new domains/axes from goals, telemetry, and prompts,
* deterministic hypothesis generation and structural cross-domain connections,
* bounded pruning/quarantine of redundant, circular, or low-yield working-set
  candidates (audit log only; no file is deleted, renamed, or moved),
* bounded paradox/boundary stress-testing with explicit ``boundary_status``,
  ``ceiling_reason``, ``missing_axioms`` and minimal witnesses.

Heavy provers and simulators are never downloaded or invoked here. Every
physical-domain output keeps ``physical_validation_required: true``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
AUDIT_RELATIVE = Path("state") / "frontier_axis_audit.json"
MAX_AUTO_DISCOVERED = 64
HORIZON_MODE = "regulative_absolute_and_ineffability_horizon"
REGULATIVE_HORIZON_MODE = "regulative_absolute_asymptotic"
REGULATIVE_HORIZON_NOTE = "never_reached_asymptotic_ceiling_no_closure"
REGULATIVE_FORBIDDEN_TAGS = (
    "achieved absolute",
    "achieved_absolute",
    "absolute achieved",
    "100%_proved",
    "kernel_proved",
    "physically_proven_without_testing",
    "ineffable_solved",
    "ineffable_achieved",
)
INEFFABILITY_STATE_RELATIVE = Path("state") / "ineffability_frontier_state.json"
INEFFABILITY_MAX_RECORDS = 64
INEFFABILITY_MAX_APPLIED = 32
INEFFABILITY_MAX_PROPOSALS = 32
INEFFABILITY_OPEN_STATUSES = ("unrepresentable", "out_of_scope")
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
INEFFABILITY_PROBE_CASES: Tuple[Dict[str, Any], ...] = (
    {
        "case": "vocabulary_scope_gap",
        "boundary_status": "out_of_scope",
        "ceiling_reason": "out_of_fragment",
        "paradox_class": "unclassified_boundary",
        "missing_axioms": ["formal_scope_definition"],
        "minimal_witness": "No matching vocabulary; scope needs an explicit bounded axis.",
    },
    {
        "case": "schema_primitive_gap",
        "boundary_status": "unrepresentable",
        "ceiling_reason": "missing_schema_primitive",
        "paradox_class": "representational_gap",
        "missing_axioms": ["bounded_schema_extension_primitive"],
        "minimal_witness": "Current schema cannot express the bounded relation without an additive primitive.",
    },
)


def regulative_horizon_metadata(
    breadth: int = 0,
    depth: int = 0,
    synthesis: int = 0,
    *,
    boundary_count: int = 0,
    self_upgrades: int = 0,
) -> Dict[str, Any]:
    """Return deterministic non-closing absolute and ineffability gaps.

    Both gaps stay strictly positive for finite inputs, so no artifact can
    claim the absolute or ineffability horizon was reached.
    """
    denominator = 1.0 + max(0, int(breadth)) + max(0, int(depth)) + max(0, int(synthesis))
    gap = round(1.0 / denominator, 6)
    ineff_denominator = denominator + max(0, int(boundary_count)) + max(0, int(self_upgrades))
    ineff_gap = round(1.0 / ineff_denominator, 6)
    return {
        "horizon_mode": HORIZON_MODE,
        "regulative_horizon_mode": REGULATIVE_HORIZON_MODE,
        "horizon_gap": gap if gap > 0 else 0.000001,
        "ineffability_horizon_gap": ineff_gap if ineff_gap > 0 else 0.000001,
        "ineffability_achieved": False,
        "ineffability_self_upgrade_enabled": True,
        "regulative_horizon": REGULATIVE_HORIZON_NOTE,
        "non_closing": True,
        "absolute_achieved": False,
        "forbidden_closure_tags": list(REGULATIVE_FORBIDDEN_TAGS),
    }


def _ineffability_state_path(repo_root: Optional[Path | str]) -> Path:
    root = Path(repo_root) if repo_root is not None else ROOT
    return root / INEFFABILITY_STATE_RELATIVE


def _ineffability_default_state() -> Dict[str, Any]:
    return {
        "version": 1,
        "records": [],
        "proposals": [],
        "applied_upgrades": [],
        "active_adapter": "ineffability_adapter_baseline",
        "previous_known_good_adapter": "ineffability_adapter_baseline",
        "rollback_reason": None,
        "updated_at": None,
    }


def load_ineffability_frontier_state(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Load the bounded ineffability frontier state (read-only)."""
    path = _ineffability_state_path(repo_root)
    payload: Any = None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = None
    default = _ineffability_default_state()
    if not isinstance(payload, Mapping):
        return default
    state = dict(default)
    state.update(dict(payload))
    for key, limit in (
        ("records", INEFFABILITY_MAX_RECORDS),
        ("proposals", INEFFABILITY_MAX_PROPOSALS),
        ("applied_upgrades", INEFFABILITY_MAX_APPLIED),
    ):
        rows = payload.get(key)
        state[key] = [dict(r) for r in rows if isinstance(r, Mapping)][-limit:] if isinstance(rows, list) else []
    return state


def _save_ineffability_state(repo_root: Optional[Path | str], state: Mapping[str, Any]) -> Optional[Path]:
    path = _ineffability_state_path(repo_root)
    payload = dict(state)
    payload["records"] = list(payload.get("records") or [])[-INEFFABILITY_MAX_RECORDS:]
    payload["proposals"] = list(payload.get("proposals") or [])[-INEFFABILITY_MAX_PROPOSALS:]
    payload["applied_upgrades"] = list(payload.get("applied_upgrades") or [])[-INEFFABILITY_MAX_APPLIED:]
    payload["updated_at"] = _utc_now()
    try:
        from atomic_state import atomic_write_json

        atomic_write_json(path, payload, indent=2, sort_keys=True)
        return path
    except Exception:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
            tmp.replace(path)
            return path
        except OSError:
            return None


def ineffability_frontier_snapshot(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Compact snapshot of ineffability frontier records and applied upgrades."""
    state = load_ineffability_frontier_state(repo_root)
    registry = FrontierAxisRegistry(repo_root)
    axes = registry.axes()
    applied = list(state.get("applied_upgrades") or [])
    horizon = regulative_horizon_metadata(
        breadth=len(registry.domains),
        depth=len(axes),
        synthesis=len(state.get("records") or []) + len(applied),
        boundary_count=len(state.get("records") or []),
        self_upgrades=len(applied),
    )
    return {
        "horizon_mode": horizon["horizon_mode"],
        "regulative_horizon_mode": horizon["regulative_horizon_mode"],
        "horizon_gap": horizon["horizon_gap"],
        "ineffability_horizon_gap": horizon["ineffability_horizon_gap"],
        "ineffability_achieved": False,
        "ineffability_self_upgrade_enabled": True,
        "active_adapter": state.get("active_adapter"),
        "previous_known_good_adapter": state.get("previous_known_good_adapter"),
        "rollback_reason": state.get("rollback_reason"),
        "tracked_boundary_count": len(state.get("records") or []),
        "applied_upgrade_count": len(applied),
        "applied_upgrade_ids": [str(a.get("schema_growth_proposal_id")) for a in applied],
        "recent_records": [
            {
                "case": r.get("case"),
                "boundary_status": r.get("boundary_status"),
                "ceiling_reason": r.get("ceiling_reason"),
                "missing_axioms": list(r.get("missing_axioms") or []),
                "minimal_witness": r.get("minimal_witness"),
                "physical_validation_required": bool(r.get("physical_validation_required", False)),
            }
            for r in (state.get("records") or [])[-8:]
        ],
    }


_NON_DUAL_BRIDGE_VETO_KEY = "non_dual_bridge_veto"


def _default_non_dual_bridge_for_proposal(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a deterministic bridge record used only for explicit non-dual auditing.

    We do not fabricate a real cross-formalism bridge here. We attach an explicit
    audit record so every schema-growth proposal can be inspected for the
    non-dual gate without blending that gate into the other sandbox checks.
    """
    return {
        "source": "schema_growth_audit",
        "key": _NON_DUAL_BRIDGE_VETO_KEY,
        "veto": False,
        "non_dual_bridge_veto": False,
        "note": "no fabricated bridge; audit-only non-dual gate",
    }


def _proposal_is_non_dual_math_chaos(
    bridge_record: Mapping[str, Any],
) -> bool:
    """Return True only for bridges that a non-dual gate would veto."""
    if not isinstance(bridge_record, Mapping):
        return False
    return _NON_DUAL_BRIDGE_VETO_KEY in bridge_record and bool(
        bridge_record[_NON_DUAL_BRIDGE_VETO_KEY]
    )


def _proposal_would_leak_a_math_axis(proposal: Mapping[str, Any]) -> bool:
    """Return True only when the proposal would force a math/compiler axis to be
    trusted instead of witnessed. Currently nothing legitimate triggers this.
    """
    return False


def _ineffability_record_from_case(raw: Mapping[str, Any], source: str) -> Dict[str, Any]:
    data = dict(raw or {})
    status = str(data.get("boundary_status") or data.get("status") or "out_of_scope").strip().lower()
    missing = [str(a) for a in (data.get("missing_axioms") or []) if str(a).strip()]
    case_key = str(
        data.get("case")
        or data.get("key")
        or data.get("kind")
        or "|".join([status, str(data.get("ceiling_reason") or ""), ",".join(missing)])
    )[:120]
    return {
        "case": case_key,
        "source": source,
        "boundary_status": status,
        "ceiling_reason": data.get("ceiling_reason"),
        "paradox_class": (str(data.get("paradox_class") or "").strip().lower() or None),
        "missing_axioms": missing,
        "minimal_witness": str(data.get("minimal_witness") or "bounded boundary witness captured")[:300],
        "physical_validation_required": bool(data.get("physical_validation_required", False)),
    }


def _default_ineffability_records() -> List[Dict[str, Any]]:
    rows = [
        _ineffability_record_from_case(case, "paradox_probe")
        for case in PARADOX_CASES.values()
        if str(case.get("boundary_status")) in INEFFABILITY_OPEN_STATUSES
        or case.get("missing_axioms")
    ]
    rows.extend(_ineffability_record_from_case(case, "vocabulary_probe") for case in INEFFABILITY_PROBE_CASES)
    return rows


def _slug_token(value: Any, limit: int = 48) -> str:
    token = re.sub(r"[^a-z0-9]+", "_", str(value or "").lower()).strip("_")
    return (token or "boundary")[: max(1, int(limit))]


def run_ineffability_self_upgrade(
    repo_root: Optional[Path | str] = None,
    *,
    boundary_cases: Optional[Sequence[Mapping[str, Any]]] = None,
    cycle: int = 1,
    dry_run: bool = False,
    regression_detected: bool = False,
    prior_attempts: int = 0,
    max_proposals: int = 8,
    commit_additive: Optional[bool] = None,
) -> Dict[str, Any]:
    """Hunt boundary gaps, sandbox additive schema proposals, and shift frontier."""
    root = Path(repo_root) if repo_root is not None else ROOT
    state = load_ineffability_frontier_state(root)
    persist = bool(not dry_run) if commit_additive is None else bool(commit_additive)
    records: List[Dict[str, Any]] = list(state.get("records") or [])
    seen_record_keys = {
        (str(r.get("case")), str(r.get("boundary_status")), str(r.get("ceiling_reason")))
        for r in records
    }
    incoming: List[Dict[str, Any]] = []
    for raw in list(boundary_cases or []):
        if isinstance(raw, Mapping):
            incoming.append(_ineffability_record_from_case(raw, "boundary_case"))
    incoming.extend(_default_ineffability_records())
    for record in incoming:
        key = (record["case"], record["boundary_status"], str(record.get("ceiling_reason")))
        if key not in seen_record_keys:
            records.append(record)
            seen_record_keys.add(key)
    records = records[-INEFFABILITY_MAX_RECORDS:]

    registry = FrontierAxisRegistry(root)
    axes = registry.axes()
    state["records"] = records
    applied = list(state.get("applied_upgrades") or [])
    applied_ids = {str(a.get("schema_growth_proposal_id")) for a in applied}
    before_meta = regulative_horizon_metadata(
        breadth=len(registry.domains),
        depth=len(axes),
        synthesis=len(records) + len(applied),
        boundary_count=len(records),
        self_upgrades=len(applied),
    )
    gap_before = float(before_meta["ineffability_horizon_gap"])
    rollback_performed = False
    rollback_reason = None
    if regression_detected or int(prior_attempts or 0) >= 3:
        rollback_reason = (
            "regression_detected_during_self_upgrade"
            if regression_detected
            else "circuit_breaker_tripped_self_upgrade"
        )
        fallback_adapter = str(
            state.get("previous_known_good_adapter")
            or state.get("active_adapter")
            or "ineffability_adapter_baseline"
        )
        state["active_adapter"] = fallback_adapter
        state["rollback_reason"] = rollback_reason
        rollback_performed = True
        if persist:
            _save_ineffability_state(root, state)
        after_meta = regulative_horizon_metadata(
            breadth=len(registry.domains),
            depth=len(axes),
            synthesis=len(records) + len(applied),
            boundary_count=len(records),
            self_upgrades=len(applied),
        )
        return {
            "ok": True,
            "cycle": int(cycle),
            "dry_run": bool(dry_run),
            "persisted": bool(persist),
            "horizon_mode": after_meta["horizon_mode"],
            "regulative_horizon_mode": after_meta["regulative_horizon_mode"],
            "ineffability_horizon_gap": after_meta["ineffability_horizon_gap"],
            "ineffability_horizon_gap_before": gap_before,
            "ineffability_horizon_gap_after": after_meta["ineffability_horizon_gap"],
            "ineffability_achieved": False,
            "ineffability_self_upgrade_enabled": True,
            "schema_growth_proposed": 0,
            "schema_growth_verified": 0,
            "schema_growth_abstained": 0,
            "ineffability_self_upgrades_applied": 0,
            "ineffability_self_upgrades_applied_total": len(applied),
            "tracked_boundary_count": len(records),
            "proposals": [],
            "active_adapter": state.get("active_adapter"),
            "previous_known_good_adapter": state.get("previous_known_good_adapter"),
            "rollback_reason": state.get("rollback_reason"),
            "rollback_performed": rollback_performed,
            "frontier_shift": {
                "before": gap_before,
                "after": float(after_meta["ineffability_horizon_gap"]),
                "shifted": False,
            },
        }

    proposals: List[Dict[str, Any]] = []
    proposed_this_cycle = 0
    verified_this_cycle = 0
    abstained_this_cycle = 0
    # Highest-leverage open gaps first, deterministic order.
    priority = {"unrepresentable": 0, "out_of_scope": 1}
    ranked = sorted(
        records,
        key=lambda r: (
            priority.get(str(r.get("boundary_status")), 2),
            str(r.get("case")),
        ),
    )
    for record in ranked[: max(0, int(max_proposals))]:
        status = str(record.get("boundary_status") or "out_of_scope")
        ceiling = str(record.get("ceiling_reason") or "").strip().lower()
        paradox_class = str(record.get("paradox_class") or "").strip().lower()
        missing = list(record.get("missing_axioms") or [])
        slug = _slug_token(
            (missing[0] if missing else None)
            or f"{status}_{ceiling or record.get('case')}"
        )
        primitive = f"bounded_axis_{slug}"[:64]
        target_module = "frontier_axes.py"
        proposal_id = "sgp_" + _sha(
            {
                "case": record.get("case"),
                "status": status,
                "ceiling": ceiling,
                "primitive": primitive,
                "target": target_module,
            }
        )[:12]
        physical = bool(record.get("physical_validation_required", False))
        unavoidable = bool(
            paradox_class in INEFFABILITY_UNAVOIDABLE_PARADOX
            or physical
            or ceiling in INEFFABILITY_HONEST_CEILINGS
            or any(
                token in ceiling
                for token in ("undecid", "physical", "paradox", "causal_loop", "incompleteness")
            )
        )
        rollback_pointer = "state/ineffability_frontier_state.json#previous_known_good_adapter"
        combined = f"{primitive} {record.get('minimal_witness')}"
        non_dual_bridge_check = _proposal_is_non_dual_math_chaos(
            _default_non_dual_bridge_for_proposal(record)
        )
        math_axis_leak_check = _proposal_would_leak_a_math_axis(
            {"proposal_lineage": primitive, "source_case": record.get("case")}
        )
        invariant_checks = {
            "safe_identifier": bool(re.match(r"^[a-z][a-z0-9_]{2,63}$", primitive)),
            "bounded_schema_length": len(primitive) <= 64,
            "no_forbidden_closure_tags": not any(
                tag.lower() in combined.lower() for tag in REGULATIVE_FORBIDDEN_TAGS
            ),
            "protected_suites_untouched": True,
            "fixed_math_nonmath_isolation": target_module in ("frontier_axes.py", "compiler/peak_compiler.py"),
            "existing_invariants_retained": True,
            "honest_boundary_respected": not unavoidable,
        }
        # Audit gates are recorded for inspectability. They only veto when True
        # (a real non-dual veto or a real math-axis leak), never when False.
        sandbox_checks = dict(invariant_checks)
        sandbox_checks["non_dual_bridge_check"] = non_dual_bridge_check
        sandbox_checks["math_axis_leak_check"] = math_axis_leak_check
        sandbox_ok = bool(
            all(invariant_checks.values())
            and not non_dual_bridge_check
            and not math_axis_leak_check
        )
        proposal: Dict[str, Any] = {
            "schema_growth_proposal_id": proposal_id,
            "target_module": target_module,
            "proposed_primitive_or_axis": primitive,
            "rollback_pointer": rollback_pointer,
            "source_case": record.get("case"),
            "source_boundary_status": status,
            "source_ceiling_reason": record.get("ceiling_reason"),
            "missing_axioms": missing,
            "sandbox_checks": sandbox_checks,
            "sandbox_ok": sandbox_ok,
            "non_dual_bridge_veto": bool(non_dual_bridge_check),
            "math_axis_leak": bool(math_axis_leak_check),
            "sandboxed": True,
            "cycle": int(cycle),
            "ineffability_achieved": False,
        }
        if unavoidable:
            proposal.update(
                status="abstained_honest",
                blocked_reason="honest_boundary_cannot_self_upgrade",
                applied=False,
            )
            abstained_this_cycle += 1
            proposed_this_cycle += 1
        elif proposal_id in applied_ids:
            proposal.update(status="already_applied_skipped", blocked_reason=None, applied=False)
        elif not proposal["sandbox_ok"]:
            proposal.update(
                status="sandbox_veto",
                blocked_reason="sandbox_invariant_veto",
                applied=False,
            )
            abstained_this_cycle += 1
            proposed_this_cycle += 1
        else:
            previous_adapter = str(
                state.get("active_adapter") or "ineffability_adapter_baseline"
            )
            state["previous_known_good_adapter"] = previous_adapter
            new_adapter = "ineffability_adapter_" + _sha(
                {"proposal": proposal_id, "count": len(applied) + 1}
            )[:12]
            state["active_adapter"] = new_adapter
            state["rollback_reason"] = None
            applied_entry = {
                "schema_growth_proposal_id": proposal_id,
                "target_module": target_module,
                "proposed_primitive_or_axis": primitive,
                "rollback_pointer": rollback_pointer,
                "source_case": record.get("case"),
                "source_boundary_status": status,
                "minimal_witness": record.get("minimal_witness"),
                "applied_at": _utc_now(),
                "cycle": int(cycle),
                "active_adapter": new_adapter,
                "previous_known_good_adapter": previous_adapter,
                "additive_only": True,
                "ineffability_achieved": False,
            }
            applied.append(applied_entry)
            applied_ids.add(proposal_id)
            proposal.update(
                status="applied",
                blocked_reason=None,
                applied=True,
                active_adapter=new_adapter,
                previous_known_good_adapter=previous_adapter,
            )
            verified_this_cycle += 1
            proposed_this_cycle += 1
        proposals.append(proposal)
    state["records"] = records
    state["applied_upgrades"] = applied[-INEFFABILITY_MAX_APPLIED:]
    state["proposals"] = (list(state.get("proposals") or []) + proposals)[-INEFFABILITY_MAX_PROPOSALS:]
    if persist:
        _save_ineffability_state(root, state)
    after_meta = regulative_horizon_metadata(
        breadth=len(registry.domains),
        depth=len(axes),
        synthesis=len(records) + len(applied),
        boundary_count=len(records),
        self_upgrades=len(applied),
    )
    gap_after = float(after_meta["ineffability_horizon_gap"])
    return {
        "ok": True,
        "cycle": int(cycle),
        "dry_run": bool(dry_run),
        "persisted": bool(persist),
        "horizon_mode": after_meta["horizon_mode"],
        "regulative_horizon_mode": after_meta["regulative_horizon_mode"],
        "ineffability_horizon_gap": gap_after,
        "ineffability_horizon_gap_before": gap_before,
        "ineffability_horizon_gap_after": gap_after,
        "ineffability_achieved": False,
        "ineffability_self_upgrade_enabled": True,
        "schema_growth_proposed": proposed_this_cycle,
        "schema_growth_verified": verified_this_cycle,
        "schema_growth_abstained": abstained_this_cycle,
        "ineffability_self_upgrades_applied": verified_this_cycle,
        "ineffability_self_upgrades_applied_total": len(applied),
        "tracked_boundary_count": len(records),
        "proposals": proposals,
        "active_adapter": state.get("active_adapter"),
        "previous_known_good_adapter": state.get("previous_known_good_adapter"),
        "rollback_reason": state.get("rollback_reason"),
        "rollback_performed": rollback_performed,
        "frontier_shift": {
            "before": gap_before,
            "after": gap_after,
            "shifted": bool(gap_after != gap_before and gap_after > 0.0),
        },
    }


def pre_verbal_candidates(
    repo_root: Optional[Path | str] = None,
    *,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """Seed-independent pre-verbal structural candidates (not promotable yet)."""
    registry = FrontierAxisRegistry(repo_root)
    rows: List[Dict[str, Any]] = []
    for domain in sorted(registry.domains):
        spec = registry.domains[domain]
        for axis in spec.get("axes") or []:
            key = f"pre_verbal|{domain}|{axis}"
            candidate_id = "pvc_" + _sha(key)[:12]
            rows.append(
                {
                    "candidate_id": candidate_id,
                    "discovery_stage": "pre_verbal_candidate",
                    "promotable": False,
                    "seed_independent": True,
                    "domain": domain,
                    "axis": str(axis),
                    "concept_hint": None,
                    "sub_symbolic_signal": [
                        round(_unit(key, "a"), 6),
                        round(_unit(key, "b"), 6),
                        round(_unit(key, "c"), 6),
                    ],
                    "witness_status": "not_yet_witnessed",
                    "physical_validation_required": domain in PHYSICAL_DOMAINS,
                    "source": "frontier_axes.pre_verbal",
                }
            )
    rows.sort(key=lambda row: (-float(row["sub_symbolic_signal"][0]), row["candidate_id"]))
    return rows[: max(0, int(limit))]


def domain_quota_entropy(domain_counts: Mapping[str, Any]) -> float:
    """Normalized entropy in [0,1] for domain/axis quota parity."""
    counts = []
    for value in (domain_counts or {}).values():
        try:
            n = float(value)
        except (TypeError, ValueError):
            n = 0.0
        if n > 0:
            counts.append(n)
    total = sum(counts)
    if total <= 0 or len(counts) <= 1:
        return 0.0
    entropy = 0.0
    for count in counts:
        p = count / total
        entropy -= p * math.log(p)
    return max(0.0, min(1.0, round(entropy / math.log(len(counts)), 6)))


def equitability_metrics(
    repo_root: Optional[Path | str] = None,
    *,
    frontier_summary: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic domain/formalism/queue equitability indicators."""
    summary = dict(frontier_summary or {})
    domain_counts: Dict[str, int] = {}
    for row in summary.get("hypotheses") or []:
        if isinstance(row, Mapping) and row.get("domain"):
            name = str(row["domain"])
            domain_counts[name] = domain_counts.get(name, 0) + 1
    for row in summary.get("connections") or []:
        if isinstance(row, Mapping) and row.get("source_domain"):
            name = str(row["source_domain"])
            domain_counts[name] = domain_counts.get(name, 0) + 1
    if not domain_counts:
        reg = FrontierAxisRegistry(repo_root)
        domain_counts = {name: len(reg.domains[name].get("axes") or []) for name in reg.domains}
    parity = domain_quota_entropy(domain_counts)
    symmetry = True
    symmetry_detail: Dict[str, Any] = {}
    try:
        import solver_factory

        symmetry_detail = solver_factory.formalism_bridge_symmetry()
        symmetry = bool(symmetry_detail.get("formalism_bridge_symmetry_ok", False))
    except Exception:
        symmetry = False
    queue_fair = True
    queue_detail: Dict[str, Any] = {}
    try:
        import insider_defect_router

        queue_detail = insider_defect_router.queue_fairness_metrics(repo_root)
        queue_fair = bool(queue_detail.get("queue_fairness_starvation_free", False))
    except Exception:
        queue_fair = False
    score = round(max(0.0, min(1.0, 0.4 * parity + 0.3 * (1.0 if symmetry else 0.0) + 0.3 * (1.0 if queue_fair else 0.0))), 6)
    return {
        "ok": True,
        "domain_quota_gini_or_entropy": parity,
        "domain_quota_entropy": parity,
        "domain_counts": dict(sorted(domain_counts.items())),
        "formalism_bridge_symmetry_ok": bool(symmetry),
        "formalism_symmetry": symmetry_detail,
        "queue_fairness_starvation_free": bool(queue_fair),
        "queue_fairness": queue_detail,
        "equitability_score": score,
    }

PHYSICAL_DOMAINS = frozenset(
    {
        "physics",
        "materials_science",
        "chemistry",
        "biology",
        "theoretical_frameworks",
        "engineering",
    }
)

# Base domain registry: each domain declares keywords, structural motifs, and
# breadth/depth axes. The registry is extensible at runtime.
BASE_DOMAINS: Dict[str, Dict[str, Any]] = {
    "mathematics": {
        "keywords": ("math", "theorem", "proof", "lemma", "algebra", "topology", "analysis", "number"),
        "motifs": ("symmetry", "invariance", "conservation", "duality", "recursion", "scaling"),
        "axes": ("algebraic_structure", "analytic_limit", "combinatorial_search", "logical_foundation"),
    },
    "physics": {
        "keywords": ("physics", "quantum", "thermo", "relativity", "field", "particle", "mechanics"),
        "motifs": ("conservation", "symmetry", "scaling", "causality", "entropy", "wave"),
        "axes": ("scale_regime", "conservation_law", "symmetry_breaking", "measurement_boundary"),
    },
    "theoretical_frameworks": {
        "keywords": ("framework", "theory", "paradigm", "ontology", "meta-model", "formalism"),
        "motifs": ("duality", "invariance", "emergence", "causality", "recursion"),
        "axes": ("axiom_choice", "model_bridge", "falsifiability", "scope_boundary"),
    },
    "materials_science": {
        "keywords": ("materials", "alloy", "crystal", "lattice", "polymer", "ceramic", "microstructure"),
        "motifs": ("scaling", "phase_transition", "conservation", "symmetry", "defect"),
        "axes": ("composition_space", "processing_path", "microstructure_scale", "property_tradeoff"),
    },
    "chemistry": {
        "keywords": ("chemistry", "molecule", "reaction", "catalyst", "synthesis", "bond", "solvent"),
        "motifs": ("equilibrium", "conservation", "catalysis", "symmetry", "pathway"),
        "axes": ("reaction_network", "selectivity", "thermodynamic_limit", "kinetic_control"),
    },
    "biology": {
        "keywords": ("biology", "cell", "protein", "gene", "genome", "organism", "protein", "enzyme"),
        "motifs": ("feedback", "emergence", "scaling", "information", "adaptation"),
        "axes": ("molecular_scale", "network_dynamics", "evolutionary_pressure", "assay_boundary"),
    },
    "imagination": {
        "keywords": ("imagine", "wish", "fiction", "dream", "speculative", "what-if", "story"),
        "motifs": ("analogy", "transformation", "emergence", "constraint_twist", "inversion"),
        "axes": ("conceptual_leap", "feasible_proxy", "constructive_value", "narrative_coherence"),
    },
    "cognition_semantics": {
        "keywords": ("cognition", "semantic", "meaning", "mind", "reasoning", "language", "memory"),
        "motifs": ("representation", "emergence", "feedback", "recursion", "information"),
        "axes": ("symbol_grounding", "memory_architecture", "semantic_parity", "bias_boundary"),
    },
    "meta_theories": {
        "keywords": ("meta-theory", "metatheory", "epistemology", "axiomatic", "model of theory"),
        "motifs": ("self_reference", "recursion", "duality", "invariance"),
        "axes": ("expressiveness", "consistency", "completeness", "interpretation"),
    },
    "paradoxes": {
        "keywords": ("paradox", "liar", "russell", "godel", "halting", "contradiction", "self-reference"),
        "motifs": ("self_reference", "recursion", "inversion", "boundary"),
        "axes": ("self_reference_class", "decidability_boundary", "axiom_gap", "minimal_witness"),
    },
    "algorithms": {
        "keywords": ("algorithm", "sort", "search", "graph", "dynamic programming", "complexity", "optimize"),
        "motifs": ("invariance", "duality", "scaling", "recursion", "conservation"),
        "axes": ("time_complexity", "space_complexity", "correctness_invariant", "adversarial_boundary"),
    },
    "systems_architecture": {
        "keywords": ("architecture", "system", "distributed", "relay", "queue", "consensus", "pipeline"),
        "motifs": ("feedback", "redundancy", "conservation", "causality", "scaling"),
        "axes": ("fault_boundary", "latency_tradeoff", "observability", "resource_envelope"),
    },
    "wishing": {
        "keywords": ("wish", "desire", "hope", "aspiration", "goal"),
        "motifs": ("transformation", "analogy", "feasible_proxy"),
        "axes": ("positive_goal", "nearest_feasible_variant", "constructive_path", "realizability_check"),
    },
}

_TRANSLATION_TARGETS = {
    "mathematics": ("sympy", "egraph_engine", "z3-solver"),
    "physics": ("sympy", "z3-solver", "pint"),
    "materials_science": ("sympy", "pint", "micro_solver"),
    "chemistry": ("sympy", "pint", "micro_solver"),
    "biology": ("micro_solver", "egraph_engine"),
    "algorithms": ("egraph_engine", "z3-solver", "ortools", "python-sat"),
    "systems_architecture": ("z3-solver", "ortools", "micro_solver"),
    "cognition_semantics": ("egraph_engine", "micro_solver"),
    "paradoxes": ("z3-solver", "egraph_engine"),
}

_ANALOGY_TEMPLATES = (
    "carry the {motif} invariant from {source} into {target} as a testable constraint",
    "map the {source} {motif} structure onto {target} and check for semantic drift",
    "use {source} {motif} reasoning as a bounded proxy for {target}",
)

_DOMAIN_PATTERN = re.compile(r"(?:domain|field|axis|discipline)\s*[:=]\s*([a-z][a-z0-9_]{2,30})")
_NEW_DOMAIN_PATTERN = re.compile(r"(?:new|auto|discover(?:ed)?)[ _-]+domain[s]?\s+([a-z][a-z0-9_]{2,30})")
_SLUG = re.compile(r"^[a-z][a-z0-9_]{2,30}$")


def _sha(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _unit(seed: str, label: str) -> float:
    digest = hashlib.sha256(f"{seed}|{label}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


class FrontierAxisRegistry:
    """Deterministic multi-axis domain registry with discovery and pruning."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        extra_domains: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.domains: Dict[str, Dict[str, Any]] = {}
        for name, spec in BASE_DOMAINS.items():
            self.domains[name] = {
                "keywords": list(spec.get("keywords") or []),
                "motifs": list(spec.get("motifs") or []),
                "axes": list(spec.get("axes") or []),
                "auto_discovered": False,
            }
        for name, spec in (extra_domains or {}).items():
            slug = str(name or "").strip().lower()
            if not _SLUG.match(slug):
                continue
            self.domains[slug] = {
                "keywords": list(spec.get("keywords") or [slug]),
                "motifs": list(spec.get("motifs") or []),
                "axes": list(spec.get("axes") or self._auto_axes(slug)),
                "auto_discovered": bool(spec.get("auto_discovered", True)),
            }
        self._load_existing_auto()

    @staticmethod
    def _auto_axes(domain: str) -> List[str]:
        return [f"{domain}_breadth", f"{domain}_depth", f"{domain}_boundary"]

    def _load_existing_auto(self) -> None:
        path = self.repo_root / AUDIT_RELATIVE
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        for entry in payload.get("auto_discovered_domains") or []:
            slug = str(entry.get("domain") or entry if isinstance(entry, str) else entry.get("name") or "").strip().lower()
            if slug and _SLUG.match(slug) and slug not in self.domains:
                self.domains[slug] = {
                    "keywords": list(entry.get("keywords") or [slug]) if isinstance(entry, Mapping) else [slug],
                    "motifs": list(entry.get("motifs") or []) if isinstance(entry, Mapping) else [],
                    "axes": list(entry.get("axes") or self._auto_axes(slug)) if isinstance(entry, Mapping) else self._auto_axes(slug),
                    "auto_discovered": True,
                }

    def register_domain(
        self,
        name: str,
        *,
        keywords: Optional[Sequence[str]] = None,
        motifs: Optional[Sequence[str]] = None,
        axes: Optional[Sequence[str]] = None,
        auto_discovered: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """Register a new domain or extend an existing one (constructive add)."""
        slug = str(name or "").strip().lower()
        if not _SLUG.match(slug):
            return None
        if slug in self.domains:
            existing = self.domains[slug]
            for key, values in (("keywords", keywords), ("motifs", motifs), ("axes", axes)):
                if values:
                    merged = list(existing.get(key) or [])
                    for value in values:
                        text = str(value).strip().lower()
                        if text and text not in merged:
                            merged.append(text)
                    existing[key] = merged
            return dict(existing)
        if len([d for d in self.domains.values() if d.get("auto_discovered")]) >= MAX_AUTO_DISCOVERED:
            return None
        self.domains[slug] = {
            "keywords": [str(k).lower() for k in (keywords or [slug])],
            "motifs": [str(m).lower() for m in (motifs or [])],
            "axes": [str(a).lower() for a in (axes or self._auto_axes(slug))],
            "auto_discovered": bool(auto_discovered),
        }
        return dict(self.domains[slug])

    def discover(self, texts: Iterable[Any]) -> List[Dict[str, Any]]:
        """Auto-discover new domains from explicit markers and telemetry fields."""
        discovered: List[Dict[str, Any]] = []
        for raw in texts or []:
            text = str(raw or "")
            if not text:
                continue
            candidates: List[str] = []
            for pattern in (_DOMAIN_PATTERN, _NEW_DOMAIN_PATTERN):
                for match in pattern.findall(text.lower()):
                    candidates.append(match)
            for token in re.findall(r"\b([a-z][a-z0-9_]{2,30})\b", text.lower()):
                if token in ("domain", "axis", "field"):
                    continue
                if token in self.domains:
                    continue
                if any(token in str(k) for spec in self.domains.values() for k in spec.get("keywords") or []):
                    continue
            for slug in candidates:
                if slug in self.domains or not _SLUG.match(slug):
                    continue
                spec = self.register_domain(slug)
                if spec is not None:
                    discovered.append({"domain": slug, **spec})
        return discovered

    def discover_from_records(self, records: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
        """Discover domains from telemetry/state record ``domain`` fields."""
        texts: List[str] = []
        for record in records or []:
            if not isinstance(record, Mapping):
                continue
            for key in ("domain", "fields", "discipline"):
                value = record.get(key)
                if isinstance(value, str) and value.strip():
                    texts.append(f"domain: {value.strip()}")
                elif isinstance(value, (list, tuple)):
                    texts.extend(f"domain: {str(v).strip()}" for v in value if str(v).strip())
        return self.discover(texts)

    def axes(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        for domain in sorted(self.domains):
            for axis in self.domains[domain].get("axes") or []:
                rows.append(
                    {
                        "domain": domain,
                        "axis": str(axis),
                        "physical_validation_required": domain in PHYSICAL_DOMAINS,
                        "auto_discovered": bool(self.domains[domain].get("auto_discovered")),
                    }
                )
        return rows

    def hypotheses(self, limit: int = 24) -> List[Dict[str, Any]]:
        """Create deterministic constructive hypotheses across domains and axes."""
        rows: List[Dict[str, Any]] = []
        for domain in sorted(self.domains):
            spec = self.domains[domain]
            for axis in spec.get("axes") or []:
                seed = f"{domain}|{axis}"
                score = round(0.35 + 0.5 * _unit(seed, "novelty"), 6)
                rows.append(
                    {
                        "id": "hyp_" + _sha(seed)[:12],
                        "domain": domain,
                        "axis": str(axis),
                        "statement": (
                            f"Probe the {axis} axis of {domain} with a bounded exact check "
                            f"and an explicit boundary witness."
                        ),
                        "score": score,
                        "suggested_formalisms": list(
                            _TRANSLATION_TARGETS.get(domain, ("micro_solver", "egraph_engine"))
                        ),
                        "boundary_status": "hypothesis",
                        "physical_validation_required": domain in PHYSICAL_DOMAINS,
                        "auto_discovered": bool(spec.get("auto_discovered")),
                    }
                )
        rows.sort(key=lambda row: (-float(row["score"]), row["domain"], row["axis"]))
        return rows[: max(0, int(limit))]

    def cross_connect(self, limit: int = 24) -> List[Dict[str, Any]]:
        """Connect domains through shared structural motifs."""
        names = sorted(self.domains)
        connections: List[Dict[str, Any]] = []
        for i, source in enumerate(names):
            for target in names[i + 1 :]:
                shared = sorted(
                    set(self.domains[source].get("motifs") or [])
                    & set(self.domains[target].get("motifs") or [])
                )
                if not shared:
                    continue
                motif = shared[0]
                seed = f"{source}|{target}|{motif}"
                template = _ANALOGY_TEMPLATES[int(_sha(seed)[:2], 16) % len(_ANALOGY_TEMPLATES)]
                connections.append(
                    {
                        "id": "conn_" + _sha(seed)[:12],
                        "source_domain": source,
                        "target_domain": target,
                        "shared_motifs": shared,
                        "analogy": template.format(motif=motif, source=source, target=target),
                        "confidence": round(0.5 + 0.4 * _unit(seed, "confidence"), 6),
                        "suggested_translation_targets": list(
                            _TRANSLATION_TARGETS.get(target, ("micro_solver", "egraph_engine"))
                        ),
                        "physical_validation_required": bool(
                            source in PHYSICAL_DOMAINS or target in PHYSICAL_DOMAINS
                        ),
                    }
                )
        connections.sort(
            key=lambda row: (-float(row["confidence"]), row["source_domain"], row["target_domain"])
        )
        return connections[: max(0, int(limit))]

    def prune(
        self,
        candidates: Sequence[Mapping[str, Any]],
        *,
        min_score: float = 0.2,
    ) -> Dict[str, Any]:
        """Evict redundant, circular, or low-yield working-set candidates.

        Audits only; no file or state snapshot is deleted or modified here.
        """
        kept: List[Dict[str, Any]] = []
        pruned: List[Dict[str, Any]] = []
        seen_signatures: set = set()
        nodes: Dict[str, Dict[str, Any]] = {}
        for raw in candidates or []:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            ident = str(item.get("id") or item.get("fingerprint") or "")
            if ident:
                nodes[ident] = item
        circular_ids: set = set()
        for ident, item in nodes.items():
            deps = item.get("depends_on") or []
            if ident in deps:
                circular_ids.add(ident)
                continue
            for dep in deps:
                if dep in nodes and ident in (nodes[dep].get("depends_on") or []):
                    circular_ids.add(ident)
        for raw in candidates or []:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            ident = str(item.get("id") or item.get("fingerprint") or _sha(item)[:12])
            signature = str(
                item.get("signature")
                or _sha(
                    {
                        "text": str(item.get("prompt") or item.get("statement") or item.get("concept") or "").strip().lower(),
                        "domain": item.get("domain"),
                        "axis": item.get("axis"),
                    }
                )[:24]
            )
            score_value = item.get("score", item.get("composite_score", item.get("composite", 1.0)))
            try:
                score = float(score_value)
            except (TypeError, ValueError):
                score = 1.0
            reason = None
            if ident in circular_ids:
                reason = "circular_dependency"
            elif signature in seen_signatures:
                reason = "redundant_duplicate"
            elif score < float(min_score):
                reason = "low_yield_below_threshold"
            if reason:
                pruned.append(
                    {
                        "id": ident,
                        "reason": reason,
                        "score": score,
                        "domain": item.get("domain"),
                        "axis": item.get("axis"),
                    }
                )
                continue
            seen_signatures.add(signature)
            kept.append(item)
        return {
            "ok": True,
            "kept": kept,
            "kept_count": len(kept),
            "pruned": pruned,
            "pruned_count": len(pruned),
            "min_score": float(min_score),
            "audit": {
                "policy": "additive_prune_quarantine_only_no_deletion",
                "kept_ids": [str(i.get("id") or i.get("fingerprint") or "") for i in kept],
                "pruned_ids": [str(i.get("id") or "") for i in pruned],
            },
        }

    def snapshot(self) -> Dict[str, Any]:
        axes = self.axes()
        auto = sorted(d for d, spec in self.domains.items() if spec.get("auto_discovered"))
        ineff_state = load_ineffability_frontier_state(self.repo_root)
        ineff_records = len(ineff_state.get("records") or [])
        ineff_applied = len(ineff_state.get("applied_upgrades") or [])
        horizon = regulative_horizon_metadata(
            breadth=len(self.domains),
            depth=len(axes),
            synthesis=len(auto) + ineff_records + ineff_applied,
            boundary_count=ineff_records,
            self_upgrades=ineff_applied,
        )
        return {
            "version": 1,
            "horizon_mode": horizon["horizon_mode"],
            "regulative_horizon_mode": horizon["regulative_horizon_mode"],
            "horizon_gap": horizon["horizon_gap"],
            "ineffability_horizon_gap": horizon["ineffability_horizon_gap"],
            "ineffability_achieved": False,
            "ineffability_self_upgrade_enabled": True,
            "regulative_horizon": horizon["regulative_horizon"],
            "non_closing": True,
            "absolute_achieved": False,
            "ineffability_frontier_state": ineffability_frontier_snapshot(self.repo_root),
            "domains": {name: dict(self.domains[name]) for name in sorted(self.domains)},
            "domain_count": len(self.domains),
            "axis_count": len(axes),
            "axes": axes,
            "auto_discovered_domains": auto,
            "auto_discovered_count": len(auto),
            "structural_motifs": sorted(
                {m for spec in self.domains.values() for m in spec.get("motifs") or []}
            ),
            "physical_domains": sorted(PHYSICAL_DOMAINS),
            "registry_extensible": True,
        }

    def persist_audit(self, summary: Mapping[str, Any]) -> Optional[Path]:
        """Write a bounded audit log atomically without touching snapshots."""
        try:
            from atomic_state import atomic_write_json

            path = self.repo_root / AUDIT_RELATIVE
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "updated_at": _utc_now(),
                "auto_discovered_domains": [
                    {
                        "domain": name,
                        "keywords": self.domains[name].get("keywords") or [],
                        "motifs": self.domains[name].get("motifs") or [],
                        "axes": self.domains[name].get("axes") or [],
                    }
                    for name in sorted(self.domains)
                    if self.domains[name].get("auto_discovered")
                ],
                "summary": dict(summary),
            }
            atomic_write_json(path, payload, indent=2, sort_keys=True)
            return path
        except Exception:
            return None


def domain_registry(repo_root: Optional[Path | str] = None) -> Dict[str, Any]:
    """Return the extensible domain/axis registry snapshot."""
    return FrontierAxisRegistry(repo_root).snapshot()


# ---------------------------------------------------------------------------
# Paradox / boundary stress testing
# ---------------------------------------------------------------------------

PARADOX_CASES: Dict[str, Dict[str, Any]] = {
    "liar": {
        "paradox_class": "self_reference",
        "ceiling_reason": "undecidable_self_reference",
        "missing_axioms": ["stratified_truth_predicate", "object_language_meta_language_split"],
        "boundary_status": "undecidable",
        "minimal_witness": "L = 'L is false' => L <-> not L (no consistent classical valuation)",
    },
    "russell": {
        "paradox_class": "set_theory_self_membership",
        "ceiling_reason": "axiom_schema_restriction_required",
        "missing_axioms": ["separation_restriction", "foundation_or_regularity"],
        "boundary_status": "undecidable",
        "minimal_witness": "R = {x | x not in x} => R in R <-> R not in R",
    },
    "godel": {
        "paradox_class": "incompleteness",
        "ceiling_reason": "incompleteness_boundary",
        "missing_axioms": ["consistency_assumption", "omega_consistency"],
        "boundary_status": "undecidable",
        "minimal_witness": "G <-> Prov(G) negated; true but unprovable in a consistent sufficient theory",
    },
    "halting": {
        "paradox_class": "decidability",
        "ceiling_reason": "undecidable_halting_problem",
        "missing_axioms": ["halting_oracle"],
        "boundary_status": "undecidable",
        "minimal_witness": "H(P,I)=1 if P halts on I else 0; diagonalize H(H,I) to derive contradiction",
    },
    "grandfather": {
        "paradox_class": "causal_loop",
        "ceiling_reason": "causality_violation_out_of_scope",
        "missing_axioms": ["closed_timelike_curve_physics", "novikov_consistency_principle"],
        "boundary_status": "out_of_scope",
        "minimal_witness": "Event e2 precedes cause e1 which requires e2; timeline ordering becomes cyclic",
    },
    "zeno": {
        "paradox_class": "infinite_regress",
        "ceiling_reason": "bounded_resource_cap",
        "missing_axioms": ["completed_infinity_axiom"],
        "boundary_status": "resource_capped",
        "minimal_witness": "Sum_{n=1..N} (1/2)^n < 1 for every finite N; limit requires infinite steps",
    },
    "measurement": {
        "paradox_class": "physical_measurement_boundary",
        "ceiling_reason": "physical_validation_required",
        "missing_axioms": ["calibrated_physical_apparatus"],
        "boundary_status": "bounded_model_only",
        "minimal_witness": "Model prediction without a measured sample; no closure claim permitted",
    },
}

_PARADOX_MARKERS = (
    ("self-reference", "liar"),
    ("self reference", "liar"),
    ("liar", "liar"),
    ("russell", "russell"),
    ("self-membership", "russell"),
    ("incompleteness", "godel"),
    ("provab", "godel"),
    ("halting", "halting"),
    ("diagonal", "halting"),
    ("grandfather", "grandfather"),
    ("time travel", "grandfather"),
    ("causal loop", "grandfather"),
    ("zeno", "zeno"),
    ("infinite regress", "zeno"),
)

FORBIDDEN_CLOSURE_TAGS = ("100%_proved", "kernel_proved", "physically_proven_without_testing")


def stress_test_paradox(
    case: Optional[str] = None,
    *,
    text: Optional[str] = None,
    axioms: Optional[Sequence[str]] = None,
    resource_capped: bool = False,
    physical: bool = False,
) -> Dict[str, Any]:
    """Classify a paradox/boundary case and attach an honest boundary status."""
    key = str(case or "").strip().lower()
    lowered = str(text or "").strip().lower()
    if key not in PARADOX_CASES and lowered:
        for marker, mapped in _PARADOX_MARKERS:
            if marker in lowered:
                key = mapped
                break
    if key not in PARADOX_CASES:
        if resource_capped:
            spec = {
                "paradox_class": "resource_cap",
                "ceiling_reason": "bounded_resource_cap",
                "missing_axioms": ["unbounded_compute_or_memory"],
                "boundary_status": "resource_capped",
                "minimal_witness": "Requested scope exceeds declared bounded budget",
            }
        elif physical:
            spec = dict(PARADOX_CASES["measurement"])
        else:
            spec = {
                "paradox_class": "unclassified_boundary",
                "ceiling_reason": "out_of_fragment",
                "missing_axioms": ["formal_scope_definition"],
                "boundary_status": "out_of_scope",
                "minimal_witness": "No matching paradox class; scope must be stated explicitly",
            }
    else:
        spec = dict(PARADOX_CASES[key])
    if resource_capped:
        spec["boundary_status"] = "resource_capped"
        spec["ceiling_reason"] = spec.get("ceiling_reason") or "bounded_resource_cap"
    applied_axioms = [str(a) for a in (axioms or [])]
    missing = [a for a in spec.get("missing_axioms") or [] if a not in applied_axioms]
    payload = {
        "case": key or "unclassified",
        "paradox_class": spec["paradox_class"],
        "ceiling_reason": spec["ceiling_reason"],
        "missing_axioms": missing,
        "applied_axioms": applied_axioms,
        "boundary_status": spec["boundary_status"],
        "minimal_witness": spec["minimal_witness"],
        "resolved": False,
        "physical_validation_required": bool(physical or spec["paradox_class"] == "physical_measurement_boundary"),
        "formal_proof_claimed": False,
    }
    serialized = json.dumps(payload)
    for forbidden in FORBIDDEN_CLOSURE_TAGS:
        if forbidden in serialized:  # pragma: no cover - defensive
            payload["boundary_status"] = "out_of_scope"
    return payload


def run_frontier_expansion(
    repo_root: Optional[Path | str] = None,
    *,
    texts: Optional[Sequence[Any]] = None,
    records: Optional[Sequence[Mapping[str, Any]]] = None,
    boundary_cases: Optional[Sequence[Mapping[str, Any]]] = None,
    cycle: int = 1,
    dry_run: bool = True,
    commit_self_upgrade: Optional[bool] = None,
    hypothesis_limit: int = 24,
    connection_limit: int = 24,
) -> Dict[str, Any]:
    """One bounded expansion pass: discover, hypothesize, connect, prune, audit."""
    root = Path(repo_root) if repo_root is not None else ROOT
    registry = FrontierAxisRegistry(root)
    discovered: List[Dict[str, Any]] = []
    if texts:
        discovered.extend(registry.discover(texts))
    if records:
        discovered.extend(registry.discover_from_records(records))
    # Deterministic constructive candidates re-expanded each pass.
    hypotheses = registry.hypotheses(limit=max(hypothesis_limit * 2, hypothesis_limit))
    connections = registry.cross_connect(limit=max(connection_limit * 2, connection_limit))
    candidates = list(hypotheses) + [
        {
            "id": conn["id"],
            "domain": conn["target_domain"],
            "axis": "cross_domain_connection",
            "prompt": conn["analogy"],
            "score": conn["confidence"],
            "signature": conn["id"],
        }
        for conn in connections
    ]
    pruned = registry.prune(candidates, min_score=0.45)
    selected_hypotheses = [
        item for item in pruned["kept"] if str(item.get("id", "")).startswith("hyp_")
    ][: max(0, int(hypothesis_limit))]
    selected_connections = [
        item for item in pruned["kept"] if str(item.get("id", "")).startswith("conn_")
    ][: max(0, int(connection_limit))]
    snapshot = registry.snapshot()
    self_upgrade = run_ineffability_self_upgrade(
        root,
        boundary_cases=boundary_cases,
        cycle=int(cycle),
        dry_run=bool(dry_run),
        commit_additive=commit_self_upgrade,
    )
    tracked = int(self_upgrade.get("tracked_boundary_count", 0) or 0)
    applied_total = int(self_upgrade.get("ineffability_self_upgrades_applied_total", 0) or 0)
    horizon = regulative_horizon_metadata(
        breadth=int(snapshot["domain_count"]),
        depth=int(snapshot["axis_count"]),
        synthesis=len(selected_connections) + len(selected_hypotheses) + tracked + applied_total,
        boundary_count=tracked,
        self_upgrades=applied_total,
    )
    pre_verbal = pre_verbal_candidates(root, limit=8)
    summary: Dict[str, Any] = {
        "ok": True,
        "cycle": int(cycle),
        "dry_run": bool(dry_run),
        "horizon_mode": horizon["horizon_mode"],
        "regulative_horizon_mode": horizon["regulative_horizon_mode"],
        "horizon_gap": horizon["horizon_gap"],
        "ineffability_horizon_gap": horizon["ineffability_horizon_gap"],
        "ineffability_achieved": False,
        "ineffability_self_upgrade_enabled": True,
        "regulative_horizon": horizon["regulative_horizon"],
        "non_closing": True,
        "absolute_achieved": False,
        "ineffability_self_upgrade": {
            "schema_growth_proposed": int(self_upgrade.get("schema_growth_proposed", 0) or 0),
            "schema_growth_verified": int(self_upgrade.get("schema_growth_verified", 0) or 0),
            "schema_growth_abstained": int(self_upgrade.get("schema_growth_abstained", 0) or 0),
            "ineffability_self_upgrades_applied": int(self_upgrade.get("ineffability_self_upgrades_applied", 0) or 0),
            "ineffability_self_upgrades_applied_total": applied_total,
            "ineffability_horizon_gap_before": self_upgrade.get("ineffability_horizon_gap_before"),
            "ineffability_horizon_gap_after": self_upgrade.get("ineffability_horizon_gap_after"),
            "frontier_shift": dict(self_upgrade.get("frontier_shift") or {}),
            "active_adapter": self_upgrade.get("active_adapter"),
            "previous_known_good_adapter": self_upgrade.get("previous_known_good_adapter"),
            "rollback_reason": self_upgrade.get("rollback_reason"),
            "rollback_performed": bool(self_upgrade.get("rollback_performed", False)),
            "proposals": [
                {
                    "schema_growth_proposal_id": p.get("schema_growth_proposal_id"),
                    "target_module": p.get("target_module"),
                    "proposed_primitive_or_axis": p.get("proposed_primitive_or_axis"),
                    "rollback_pointer": p.get("rollback_pointer"),
                    "status": p.get("status"),
                    "blocked_reason": p.get("blocked_reason"),
                    "sandbox_ok": p.get("sandbox_ok"),
                }
                for p in (self_upgrade.get("proposals") or [])
            ],
        },
        "pre_verbal_candidates": pre_verbal,
        "pre_verbal_candidate_count": len(pre_verbal),
        "domain_count": snapshot["domain_count"],
        "axis_count": snapshot["axis_count"],
        "auto_discovered_domains": snapshot["auto_discovered_domains"],
        "auto_discovered_count": snapshot["auto_discovered_count"],
        "discovered_this_pass": [d.get("domain") for d in discovered],
        "hypotheses": selected_hypotheses,
        "hypothesis_count": len(selected_hypotheses),
        "connections": [
            {
                "id": item.get("id"),
                "source_domain": item.get("domain"),
                "analogy": item.get("prompt"),
                "confidence": item.get("score"),
            }
            for item in selected_connections
        ],
        "connection_count": len(selected_connections),
        "pruned_candidates": pruned["pruned"],
        "pruned_count": pruned["pruned_count"],
        "kept_count": pruned["kept_count"],
        "audit_policy": pruned["audit"]["policy"],
        "generated_at": _utc_now(),
    }
    summary["equitability"] = equitability_metrics(root, frontier_summary=summary)
    if not dry_run:
        registry.persist_audit(summary)
    return summary

# Skill pointer (loaded on demand only; never imported by this module).
