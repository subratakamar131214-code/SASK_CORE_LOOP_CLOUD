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
    branch_state = _read_json(root / "state" / "lookahead_branches.json")
    branch_totals = branch_state.get("totals") if isinstance(branch_state.get("totals"), dict) else {}
    harvest_index = _read_json(root / "data" / "harvested" / "index.json")
    harvest_totals = harvest_index.get("totals") if isinstance(harvest_index.get("totals"), dict) else {}
    trigger_state = _read_json(root / "state" / "adapter_trigger_state.json")
    measured_peak = (
        round(float(rss_mb_peak), 3) if rss_mb_peak is not None else peak_rss_mb()
    )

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
    }


def summary() -> Dict[str, Any]:
    return collect_extended_telemetry()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Print extended telemetry snapshot")
    parser.add_argument("--repo-root", default=str(ROOT))
    args = parser.parse_args()
    print(json.dumps(collect_extended_telemetry(args.repo_root), indent=2, sort_keys=True))
