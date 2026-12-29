"""Extended telemetry collector for SASK v2.0-autonomy.

Reads existing state files and registry probes (no writes, no fabrication) and
returns the appended telemetry fields required by the autonomy loop. Missing
files fall back to zero/empty defaults so old deployments keep working.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import solver_registry

ROOT = Path(__file__).resolve().parent

EXTENDED_KEYS = (
    "tools_used",
    "language_backends_active",
    "domain_variant_coverage",
    "fragment_coverage",
    "axiom_violations",
    "unknown_undecidable_count",
    "units_valid",
    "counterexamples_repaired",
    "branches_pruned",
    "branches_rescued_lookahead",
    "harvested_records",
    "rlvr_samples_logged",
    "adapter_trigger_ready",
    "adapter_type_queued",
    "rss_mb_peak",
    "solver_gaps_detected",
    "signal_starvation_warning",
    "signal_samples",
    "signal_floor_met",
    "trigger_block_reason",
    "signal_rate_window",
    "abstention_ratio",
    "outcome_entropy_bits",
    "priority_task_families",
    "sft_samples_built",
    "preference_pairs_built",
    "active_adapter",
    "previous_known_good_adapter",
    "rollback_reason",
    "translation_semantic_mismatch",
    "instabox_solver_env_status",
    "instabox_solver_env_ok",
    "free_disk_mb",
    "disk_usage_pct",
    "inode_usage_pct",
    "storage_pressure_warning",
    "quota_backoff_warning",
    "github_rate_limit_warning",
    "instabox_rate_limit_warning",
    "github_auth_warning",
    "instabox_auth_warning",
    "log_sizes",
    "requires_sat_cp_sat_over_z3",
    "requires_sat_cp_sat_over_z3_pending",
    "organic_signal_samples",
    "organic_signal_rate_window",
    "organic_signal_starvation_warning",
    "dry_run_signal_samples",
    "seeded_signal_samples",
    "signal_origin_counts",
    "ceiling_reason_counts",
    "baked_working_set_slots",
    "baked_working_set_bytes",
    "baked_working_set_promotions",
    "baked_working_set_evictions",
    "baked_working_set_blocked_drift",
    "ephemeral_created",
    "ephemeral_destroyed",
    "baked_adapter_pointer",
    "optional_solver_packages",
    "demand_triggered_installs",
    "shadow_promotions",
    "shadow_vetoes",
    "shadow_discards",
    "shadow_paired_trials",
    "shadow_blocked_headroom",
    "shadow_blocked_quota",
    "shadow_blocked_cooldown",
    "shadow_sandbox_mutations_detected",
    "shadow_last_veto_reason",
    "shadow_last_discard_reason",
    "shadow_last_blind_spot_status",
    "micro_solver_fallback_used",
    "micro_solver_ephemeral_created",
    "micro_solver_ephemeral_destroyed",
    "micro_solver_promoted_baked",
    "micro_solver_quarantined",
    "micro_solver_rejected",
    "micro_solver_assurance_tags",
)


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return payload
    except (OSError, ValueError, TypeError):
        pass
    return {}


def peak_rss_mb() -> Optional[float]:
    """Peak resident set size in MB.

    Uses ``resource.getrusage(RUSAGE_SELF).ru_maxrss`` on Linux/macOS and falls
    back to the current-RSS reader in ``cycle_telemetry`` (``/proc/self/status``
    or Win32 ``GetProcessMemoryInfo``). Returns ``None`` when unmeasurable.
    """
    try:
        import resource

        usage = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        if usage > 0:
            if sys.platform == "darwin":
                return round(usage / (1024.0 * 1024.0), 3)
            return round(usage / 1024.0, 3)
    except Exception:
        pass
    try:
        from cycle_telemetry import _rss_mb

        current = _rss_mb()
        if current is not None:
            return round(float(current), 3)
    except Exception:
        pass
    return None


def collect_extended_telemetry(
    repo_root: Optional[Path | str] = None,
    *,
    rss_mb_peak: Optional[float] = None,
) -> Dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else ROOT
    snap = solver_registry.snapshot()
    tools_used: List[str] = list(snap.get("available") or [])
    language_adapters = {"rust_backend", "rattle_adapter", "blood_experimental", "lean4", "coq", "isabelle"}
    language_backends_active = [name for name in tools_used if name in language_adapters]

    gap_state = _read_json(root / "state" / "solver_gaps.json")
    gaps = gap_state.get("gaps") if isinstance(gap_state.get("gaps"), list) else []
    escalation_counters = (
        gap_state.get("escalation_counters")
        if isinstance(gap_state.get("escalation_counters"), dict)
        else {}
    )
    branch_state = _read_json(root / "state" / "lookahead_branches.json")
    branch_totals = branch_state.get("totals") if isinstance(branch_state.get("totals"), dict) else {}
    harvest_index = _read_json(root / "data" / "harvested" / "index.json")
    harvest_totals = harvest_index.get("totals") if isinstance(harvest_index.get("totals"), dict) else {}
    trigger_state = _read_json(root / "state" / "adapter_trigger_state.json")
    measured_peak = (
        round(float(rss_mb_peak), 3) if rss_mb_peak is not None else peak_rss_mb()
    )
    monitor = harvest_index.get("signal_monitor")
    if not isinstance(monitor, dict):
        try:
            from data_harvester import signal_monitor as build_monitor

            monitor = build_monitor(list(harvest_index.get("outcome_window") or []))
        except Exception:
            monitor = {}
    organic_monitor = harvest_index.get("organic_signal_monitor")
    if not isinstance(organic_monitor, dict):
        try:
            from data_harvester import signal_monitor as build_monitor

            organic_monitor = build_monitor(
                list(harvest_index.get("organic_outcome_window") or [])
            )
        except Exception:
            organic_monitor = {}
    dry_run_monitor = harvest_index.get("dry_run_signal_monitor")
    if not isinstance(dry_run_monitor, dict):
        try:
            from data_harvester import signal_monitor as build_monitor

            dry_run_monitor = build_monitor(
                list(harvest_index.get("dry_run_outcome_window") or [])
            )
        except Exception:
            dry_run_monitor = {}
    seed_monitor = harvest_index.get("seed_signal_monitor")
    if not isinstance(seed_monitor, dict):
        try:
            from data_harvester import signal_monitor as build_monitor

            seed_monitor = build_monitor(
                list(harvest_index.get("seed_outcome_window") or [])
            )
        except Exception:
            seed_monitor = {}
    origin_counts = harvest_index.get("signal_origin_counts")
    if not isinstance(origin_counts, dict):
        origin_counts = dict(harvest_totals.get("by_origin") or {})
    ceiling_reason_counts = harvest_index.get("ceiling_reason_counts")
    if not isinstance(ceiling_reason_counts, dict):
        ceiling_reason_counts = dict(harvest_totals.get("ceiling_reasons") or {})
    try:
        import translation_parity

        parity = translation_parity.run_parity_checks(root)
    except Exception:
        parity = {}
    try:
        import ops_headroom

        headroom = ops_headroom.headroom_summary(root)
    except Exception:
        headroom = {}
    try:
        import working_set

        working = working_set.summary(root)
    except Exception:
        working = {}
    try:
        import shadow_lane

        shadow = shadow_lane.summary(root)
    except Exception:
        shadow = {}
    micro_state = _read_json(root / "state" / "micro_solver_state.json")
    micro_counters = (
        micro_state.get("counters")
        if isinstance(micro_state.get("counters"), dict)
        else {}
    )
    micro_tags = (
        micro_state.get("assurance_tags_emitted")
        if isinstance(micro_state.get("assurance_tags_emitted"), dict)
        else {}
    )
    micro_fallback_used = bool(gap_state.get("micro_solver_fallback_used", False)) or any(
        isinstance(gap, dict) and bool(gap.get("micro_solver_fallback_used"))
        for gap in gaps
    )
    escalation_pending = 0
    optional_missing = set(str(x) for x in (headroom.get("optional_missing") or []))
    if "python-sat" in optional_missing:
        escalation_pending += 2
    if "ortools" in optional_missing:
        escalation_pending += 4

    return {
        "tools_used": tools_used,
        "language_backends_active": language_backends_active,
        "domain_variant_coverage": dict(snap.get("domain_variant_coverage") or {}),
        "fragment_coverage": dict(snap.get("fragment_coverage") or {}),
        "axiom_violations": int(harvest_totals.get("axiom_violations", 0) or 0),
        "unknown_undecidable_count": int(harvest_totals.get("unknown_undecidable_count", 0) or 0),
        "units_valid": int(harvest_totals.get("units_valid", 0) or 0),
        "counterexamples_repaired": int(branch_totals.get("counterexamples_repaired", 0) or 0),
        "branches_pruned": int(branch_totals.get("branches_pruned", 0) or 0),
        "branches_rescued_lookahead": int(branch_totals.get("branches_rescued_lookahead", 0) or 0),
        "harvested_records": int(harvest_totals.get("harvested_records", 0) or 0),
        "rlvr_samples_logged": int(trigger_state.get("rlvr_samples_logged", 0) or 0),
        "adapter_trigger_ready": bool(trigger_state.get("adapter_trigger_ready", False)),
        "adapter_type_queued": str(trigger_state.get("adapter_type_queued", "none") or "none"),
        "rss_mb_peak": measured_peak,
        "solver_gaps_detected": len(gaps),
        "signal_starvation_warning": bool(monitor.get("signal_starvation_warning", False)),
        "signal_samples": int(trigger_state.get("signal_samples", 0) or 0),
        "signal_floor_met": bool(trigger_state.get("signal_floor_met", False)),
        "trigger_block_reason": trigger_state.get("trigger_block_reason"),
        "signal_rate_window": float(monitor.get("signal_rate", 0.0) or 0.0),
        "abstention_ratio": float(monitor.get("abstention_ratio", 0.0) or 0.0),
        "outcome_entropy_bits": float(monitor.get("outcome_entropy_bits", 0.0) or 0.0),
        "priority_task_families": list(monitor.get("priority_task_families") or []),
        "sft_samples_built": int(trigger_state.get("sft_samples_built", 0) or 0),
        "preference_pairs_built": int(trigger_state.get("preference_pairs_built", 0) or 0),
        "active_adapter": str(trigger_state.get("active_adapter", "base") or "base"),
        "previous_known_good_adapter": str(
            trigger_state.get("previous_known_good_adapter", "base") or "base"
        ),
        "rollback_reason": trigger_state.get("rollback_reason"),
        "translation_semantic_mismatch": bool(
            parity.get("translation_semantic_mismatch", False)
        ),
        "instabox_solver_env_status": str(
            headroom.get("instabox_solver_env_status", "ok") or "ok"
        ),
        "instabox_solver_env_ok": bool(headroom.get("instabox_solver_env_ok", True)),
        "free_disk_mb": headroom.get("free_disk_mb"),
        "disk_usage_pct": headroom.get("disk_usage_pct"),
        "inode_usage_pct": headroom.get("inode_usage_pct"),
        "storage_pressure_warning": bool(headroom.get("storage_pressure_warning", False)),
        "quota_backoff_warning": bool(headroom.get("quota_backoff_warning", False)),
        "github_rate_limit_warning": bool(headroom.get("github_rate_limit_warning", False)),
        "instabox_rate_limit_warning": bool(
            headroom.get("instabox_rate_limit_warning", False)
        ),
        "github_auth_warning": bool(headroom.get("github_auth_warning", False)),
        "instabox_auth_warning": bool(headroom.get("instabox_auth_warning", False)),
        "log_sizes": dict(headroom.get("log_sizes") or {}),
        "requires_sat_cp_sat_over_z3": int(
            escalation_counters.get("requires_sat_cp_sat_over_z3", 0) or 0
        ),
        "requires_sat_cp_sat_over_z3_pending": int(escalation_pending),
        "organic_signal_samples": int(organic_monitor.get("signal_samples", 0) or 0),
        "organic_signal_rate_window": float(organic_monitor.get("signal_rate", 0.0) or 0.0),
        "organic_signal_starvation_warning": bool(
            organic_monitor.get("signal_starvation_warning", False)
        ),
        "dry_run_signal_samples": int(dry_run_monitor.get("signal_samples", 0) or 0),
        "seeded_signal_samples": int(seed_monitor.get("signal_samples", 0) or 0),
        "signal_origin_counts": {str(k): int(v or 0) for k, v in origin_counts.items()},
        "ceiling_reason_counts": {
            str(k): int(v or 0) for k, v in ceiling_reason_counts.items()
        },
        "baked_working_set_slots": int(working.get("baked_slots", 0) or 0),
        "baked_working_set_bytes": int(working.get("baked_bytes", 0) or 0),
        "baked_working_set_promotions": int(working.get("promotions", 0) or 0),
        "baked_working_set_evictions": int(working.get("evictions", 0) or 0),
        "baked_working_set_blocked_drift": int(
            working.get("blocked_drift_promotions", 0) or 0
        ),
        "ephemeral_created": int(working.get("ephemeral_created", 0) or 0),
        "ephemeral_destroyed": int(working.get("ephemeral_destroyed", 0) or 0),
        "baked_adapter_pointer": dict(
            working.get("adapter_pointer")
            or {
                "active_adapter": str(trigger_state.get("active_adapter", "base") or "base"),
                "previous_known_good_adapter": str(
                    trigger_state.get("previous_known_good_adapter", "base") or "base"
                ),
                "rollback_reason": trigger_state.get("rollback_reason"),
            }
        ),
        "optional_solver_packages": dict(headroom.get("optional_packages") or {}),
        "demand_triggered_installs": dict(
            headroom.get("demand_triggered_installs") or {}
        ),
        "shadow_promotions": int(shadow.get("promotions", 0) or 0),
        "shadow_vetoes": int(shadow.get("vetoes", 0) or 0),
        "shadow_discards": int(shadow.get("discards", 0) or 0),
        "shadow_paired_trials": int(shadow.get("paired_trials", 0) or 0),
        "shadow_blocked_headroom": int(shadow.get("blocked_headroom", 0) or 0),
        "shadow_blocked_quota": int(shadow.get("blocked_quota", 0) or 0),
        "shadow_blocked_cooldown": int(shadow.get("blocked_cooldown", 0) or 0),
        "shadow_sandbox_mutations_detected": int(
            shadow.get("sandbox_mutations_detected", 0) or 0
        ),
        "shadow_last_veto_reason": shadow.get("last_veto_reason"),
        "shadow_last_discard_reason": shadow.get("last_discard_reason"),
        "shadow_last_blind_spot_status": shadow.get("last_blind_spot_status"),
        "micro_solver_fallback_used": micro_fallback_used,
        "micro_solver_ephemeral_created": int(micro_counters.get("ephemeral_created", 0) or 0),
        "micro_solver_ephemeral_destroyed": int(
            micro_counters.get("ephemeral_destroyed", 0) or 0
        ),
        "micro_solver_promoted_baked": int(working.get("baked_slots", 0) or 0),
        "micro_solver_quarantined": int(micro_counters.get("quarantined", 0) or 0),
        "micro_solver_rejected": int(micro_counters.get("rejected", 0) or 0),
        "micro_solver_assurance_tags": {
            str(k): int(v or 0) for k, v in micro_tags.items()
        },
    }


def summary() -> Dict[str, Any]:
    return collect_extended_telemetry()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Print extended telemetry snapshot")
    parser.add_argument("--repo-root", default=str(ROOT))
    args = parser.parse_args()
    print(json.dumps(collect_extended_telemetry(args.repo_root), indent=2, sort_keys=True))
