#!/usr/bin/env python3
"""Run real dimensional-analysis candidate tasks with pint.

Each task is checked with pint unit algebra. Results are written as honest
harvester input records under ``data/traces/units_probe.jsonl`` with explicit
solver metadata and ``units_valid`` set only when the unit check actually ran.
When pint is unavailable, records are marked ``out_of_fragment``.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CANDIDATE_TASKS: List[Dict[str, str]] = [
    {"id": "units_speed_time_to_distance", "lhs": "5 m/s * 2 s", "rhs": "10 m"},
    {"id": "units_distance_time_to_speed", "lhs": "12 km / 2 h", "rhs": "6 km/h"},
    {"id": "units_mixed_dimension_sum", "lhs": "1 m + 1 s", "rhs": "2 m"},
]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _check_with_pint(task: Dict[str, str], ureg: Any) -> Dict[str, Any]:
    from pint import DimensionalityError

    try:
        lhs = ureg.Quantity(task["lhs"])
        rhs = ureg.Quantity(task["rhs"])
    except DimensionalityError as exc:
        return {
            "outcome": "disproved_with_counterexample",
            "units_valid": True,
            "counterexample": {"lhs": task["lhs"], "rhs": task["rhs"], "error": type(exc).__name__},
            "reason": "dimensional_mismatch",
        }
    except Exception as exc:
        return {
            "outcome": "out_of_fragment",
            "units_valid": False,
            "reason": f"unit_parse_error:{type(exc).__name__}",
        }
    if not lhs.is_compatible_with(rhs):
        return {
            "outcome": "disproved_with_counterexample",
            "units_valid": True,
            "counterexample": {
                "lhs": task["lhs"],
                "rhs": task["rhs"],
                "lhs_dim": str(lhs.dimensionality),
                "rhs_dim": str(rhs.dimensionality),
            },
            "reason": "incompatible_dimensions",
        }
    try:
        equal = bool(abs(float(lhs.to(rhs.units).magnitude) - float(rhs.magnitude)) < 1e-12)
    except Exception:
        equal = False
    if equal:
        return {
            "outcome": "proved",
            "units_valid": True,
            "witness": {"value": str(lhs.to(rhs.units)), "rhs": task["rhs"]},
            "reason": "dimensionally_consistent_exact_value",
        }
    return {
        "outcome": "disproved_with_counterexample",
        "units_valid": True,
        "counterexample": {
            "lhs": str(lhs.to(rhs.units)),
            "rhs": task["rhs"],
        },
        "reason": "value_mismatch_same_dimension",
    }


def probe_tasks() -> List[Dict[str, Any]]:
    try:
        import pint

        ureg = pint.UnitRegistry()
        available = True
        version = getattr(pint, "__version__", "unknown")
    except Exception:
        ureg = None
        available = False
        version = None
    records: List[Dict[str, Any]] = []
    for task in CANDIDATE_TASKS:
        base = {
            "record_type": "unit_check_probe",
            "ts": _utc_now(),
            "prompt": task["id"],
            "id": task["id"],
            "domain": "dimensional_analysis",
            "variant": "unit_check",
            "language_or_solver": "pint" if available else "pint (unavailable)",
            "logic_system": "dimensional algebra (model-level units)",
            "axioms": ["multiplicative unit algebra"],
            "domain_assumptions": ["model-level only", "no physical validation claim"],
            "trusted_base": "pint external units library",
            "maturity_tier": "stable",
            "lhs": task["lhs"],
            "rhs": task["rhs"],
        }
        if available and ureg is not None:
            record = {**base, **_check_with_pint(task, ureg)}
        else:
            record = {
                **base,
                "outcome": "out_of_fragment",
                "units_valid": False,
                "reason": "pint_unavailable",
            }
        records.append(record)
    return records


def write_trace(repo_root: Path, records: Sequence[Dict[str, Any]]) -> Path:
    target = repo_root / "data" / "traces" / "units_probe.jsonl"
    from atomic_state import atomic_write_text

    target.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(json.dumps(r, sort_keys=True, separators=(",", ":"), default=str) for r in records)
    atomic_write_text(target, payload + ("\n" if records else ""))
    return target


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Probe unit checks with pint")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--harvest", action="store_true", help="ingest the probe trace into harvested shards")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.repo_root)
    records = probe_tasks()
    trace = write_trace(root, records)
    summary: Dict[str, Any] = {
        "ok": True,
        "trace": trace.relative_to(root).as_posix(),
        "tasks": len(records),
        "units_valid": sum(1 for r in records if r.get("units_valid")),
        "outcomes": {
            outcome: sum(1 for r in records if r.get("outcome") == outcome)
            for outcome in sorted({str(r.get("outcome")) for r in records})
        },
    }
    if args.harvest:
        from data_harvester import Harvester

        harvested = Harvester(root).harvest(stream_paths=[trace])
        summary["harvest"] = harvested
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
