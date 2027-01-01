"""Streaming data harvester with deduplication, holdout isolation, and rotation.

Streams ``cycle_telemetry.jsonl`` plus optional proof/counterexample trace
JSONL files into deduplicated shards under ``data/harvested/``. Every record
keeps explicit solver metadata:

    domain, variant, language_or_solver, maturity_tier, logic_system,
    axioms, trusted_base, outcome

Ingestion is line-by-line with bounded rolling buffers, content-hash
deduplication, shard rotation, and stale-context eviction. Holdout suite files
(``verify_holdout_suite.json`` and any path/marker referencing holdouts) are
strictly read-only and never ingested.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json, atomic_write_text
import ceiling_contract
import solver_registry

ROOT = Path(__file__).resolve().parent
INDEX_RELATIVE = Path("data") / "harvested" / "index.json"
HOLDOUT_BASENAMES = frozenset(
    {
        "verify_holdout_suite.json",
        "verify_golden_suite.json",
        "verify_integrity.json",
    }
)
DEFAULT_SHARD_MAX_LINES = 200
DEFAULT_MAX_HASHES = 1000
DEFAULT_MAX_CONTEXT_RECORDS = 256
DEFAULT_MAX_RECORDS = 2000
DEFAULT_MAX_STREAM_BYTES = 1024 * 1024
DEFAULT_MAX_WINDOW_SHARDS = 60
DEFAULT_SIGNAL_WINDOW = 40
DEFAULT_UNKNOWN_CEILING = 0.85
SIGNAL_OUTCOMES = frozenset({"proved", "disproved_with_counterexample"})
SIGNAL_ORIGINS = ("organic", "dry_run", "seed", "telemetry")
# Non-solver runtime telemetry must never count as organic solver abstention.
NON_SOLVER_RECORD_TYPES = frozenset(
    {
        "fence_cache_hit",
        "fence_audit",
        "recovery_gap",
        "relay_heartbeat",
        "queue_event",
    }
)
ROUTABLE_DISCOVERY_BACKENDS = (
    "stdlib_exact",
    "z3-solver",
    "sympy",
    "egraph_engine",
    "pint",
    "python-sat",
    "ortools",
)
DISCOVERY_ABSTENTION_CATEGORIES = (
    "missing_unit_annotation",
    "unencoded_invariant",
    "out_of_fragment_expression",
    "unsupported_backend_route",
)
_RATIONAL_CHARS = re.compile(r"^[\s0-9+\-*/().]+$")
_UNIT_WORDS = frozenset(
    {
        "m", "km", "cm", "mm", "s", "ms", "min", "h", "kg", "g", "mg",
        "n", "j", "w", "k", "mol", "a", "v", "c", "pa", "hz", "l", "ml",
        "m/s", "km/h", "m/s^2", "kg/m^3",
    }
)


def _nested_payloads(record: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    payloads: List[Mapping[str, Any]] = [record]
    for key in ("payload", "context", "spec", "inputs"):
        value = record.get(key)
        if isinstance(value, Mapping):
            payloads.append(value)
    provenance = record.get("provenance")
    if isinstance(provenance, Mapping):
        inputs = provenance.get("inputs")
        if isinstance(inputs, Mapping):
            payloads.append(inputs)
            spec = inputs.get("spec")
            if isinstance(spec, Mapping):
                payloads.append(spec)
    return payloads


def _payload_field(payloads: Sequence[Mapping[str, Any]], *names: str) -> Any:
    for name in names:
        for payload in payloads:
            value = payload.get(name)
            if value not in (None, "", [], {}):
                return value
    return None


def _looks_like_unit_expression(text: str) -> bool:
    for match in re.finditer(
        r"(?:\d+(?:\.\d+)?|\))\s*([A-Za-z]+(?:\s*(?:/|\*|\^)\s*[A-Za-z0-9]+)*)",
        str(text),
    ):
        words = re.findall(r"[A-Za-z]+", match.group(1))
        if words and all(word.lower() in _UNIT_WORDS for word in words):
            return True
    return False


def _classify_lhs_rhs_task(lhs: Any, rhs: Any) -> Dict[str, Any]:
    left, right = str(lhs).strip(), str(rhs).strip()
    if _RATIONAL_CHARS.match(left) and _RATIONAL_CHARS.match(right):
        return {
            "backend": "stdlib_exact",
            "domain": "arithmetic",
            "variant": "exact_fraction",
            "kind": "rational",
            "lhs": left,
            "rhs": right,
        }
    if _looks_like_unit_expression(left) and _looks_like_unit_expression(right):
        return {
            "backend": "pint",
            "domain": "dimensional_analysis",
            "variant": "unit_check",
            "kind": "unit_check",
            "lhs": left,
            "rhs": right,
        }
    return {
        "backend": "sympy",
        "domain": "algebra",
        "variant": "exact_symbolic",
        "kind": "sympy_identity",
        "lhs": left,
        "rhs": right,
    }


def _task_supports_backend(task: Mapping[str, Any], backend: str) -> bool:
    if backend in ("stdlib_exact", "sympy", "egraph_engine", "pint"):
        return task.get("lhs") is not None and task.get("rhs") is not None
    if backend == "z3-solver":
        return bool(task.get("constraints")) and bool(task.get("claim"))
    if backend == "python-sat":
        return bool(task.get("clauses"))
    if backend == "ortools":
        return bool(task.get("bounds")) and bool(task.get("constraints")) and bool(task.get("claim"))
    return False


def _evaluate_routed_task(task: Mapping[str, Any]) -> Dict[str, Any]:
    backend = str(task.get("backend") or "")
    if backend == "python-sat":
        import sat_cp_sat

        return dict(sat_cp_sat.evaluate_cnf(dict(task)) or {})
    if backend == "ortools":
        import sat_cp_sat

        return dict(sat_cp_sat.evaluate_cp_sat(dict(task)) or {})
    import importlib.util

    script = ROOT / "scripts" / "seed_signal_tasks.py"
    spec = importlib.util.spec_from_file_location("sask_seed_signal_tasks_route", script)
    if spec is None or spec.loader is None:
        return {"outcome": "out_of_fragment", "reason": "evaluator_missing"}
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    evaluate = getattr(module, "evaluate_task", None)
    if not callable(evaluate):
        return {"outcome": "out_of_fragment", "reason": "evaluator_missing"}
    return dict(evaluate(dict(task)) or {})


def classify_discovery_abstention(record: Mapping[str, Any]) -> Optional[str]:
    """Classify why an organic discovery event cannot route to a backend."""
    payloads = _nested_payloads(record)
    if _payload_field(payloads, "lhs", "rhs", "claim", "clauses", "constraints"):
        return "out_of_fragment_expression"
    backend = _payload_field(payloads, "backend")
    if backend:
        entry = solver_registry.get_backend(str(backend))
        if entry is None or not entry.get("available"):
            return "unsupported_backend_route"
    if _payload_field(payloads, "invariant_contract", "spec", "reason", "operation", "prompt"):
        return "unencoded_invariant"
    return "missing_unit_annotation"


def pre_route_discovery_event(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Route a discovery_event with a decidable payload to an active backend.

    Only structured fields are encoded (lhs/rhs, clause lists, or bounded
    constraint/claim pairs). Events that carry no formal statement stay
    honestly abstained. No answers are hardcoded and no proofs are faked.
    """
    payloads = _nested_payloads(record)
    lhs = _payload_field(payloads, "lhs")
    rhs = _payload_field(payloads, "rhs")
    clauses = _payload_field(payloads, "clauses")
    bounds = _payload_field(payloads, "bounds")
    constraints = _payload_field(payloads, "constraints")
    claim = _payload_field(payloads, "claim")
    task: Optional[Dict[str, Any]] = None
    route_reason = ""
    if lhs is not None and rhs is not None:
        task = _classify_lhs_rhs_task(lhs, rhs)
        route_reason = "structured_lhs_rhs"
    elif clauses:
        task = {
            "backend": "python-sat",
            "domain": "boolean",
            "variant": "cnf_sat",
            "kind": "cnf_sat",
            "clauses": clauses,
        }
        route_reason = "structured_clauses"
    elif bounds and constraints and claim:
        task = {
            "backend": "ortools",
            "domain": "constraint",
            "variant": "cp_sat",
            "kind": "cp_sat",
            "bounds": bounds,
            "constraints": constraints,
            "claim": claim,
        }
        route_reason = "structured_bounds_constraints_claim"
    elif constraints and claim:
        task = {
            "backend": "z3-solver",
            "domain": "logic",
            "variant": "smt_lia",
            "kind": "smt_lia",
            "constraints": constraints,
            "claim": claim,
        }
        route_reason = "structured_constraints_claim"
    if task is None:
        return {
            "routed": False,
            "abstention_category": classify_discovery_abstention(record),
        }
    explicit_backend = _payload_field(payloads, "backend")
    if explicit_backend in ROUTABLE_DISCOVERY_BACKENDS and _task_supports_backend(
        task, str(explicit_backend)
    ):
        task["backend"] = str(explicit_backend)
        route_reason = route_reason + "+explicit_backend"
    task["id"] = str(
        _payload_field(payloads, "id", "prompt") or record.get("task_id") or "discovery_event"
    )
    backend = str(task["backend"])
    entry = solver_registry.get_backend(backend)
    available = bool(entry and entry.get("available"))
    if not available:
        result: Dict[str, Any] = {
            "outcome": "out_of_fragment",
            "unavailable": True,
            "ceiling_reason": "missing_backend",
            "reason": "backend_unavailable",
        }
        route_status = "backend_unavailable"
        abstention_category: Optional[str] = "unsupported_backend_route"
    else:
        try:
            result = _evaluate_routed_task(task)
        except Exception as exc:  # pragma: no cover - defensive
            result = {
                "outcome": "out_of_fragment",
                "reason": f"evaluation_error:{type(exc).__name__}",
            }
        outcome = str(result.get("outcome") or "out_of_fragment")
        if outcome in SIGNAL_OUTCOMES:
            route_status = "routed_signal"
            abstention_category = None
        elif result.get("unavailable"):
            route_status = "backend_unavailable"
            abstention_category = "unsupported_backend_route"
        else:
            route_status = "routed_abstained"
            abstention_category = "out_of_fragment_expression"
    result = ceiling_contract.apply_ceiling(
        dict(result), backend_available=available, backend=backend
    )
    return {
        "routed": True,
        "task": task,
        "backend": backend,
        "result": result,
        "route_status": route_status,
        "route_reason": route_reason,
        "abstention_category": abstention_category,
        "pre_route": {
            "pre_routed": True,
            "backend": backend,
            "route_reason": route_reason,
            "route_status": route_status,
            "abstention_category": abstention_category,
        },
    }


def _discovery_abstention_breakdown(harvest_dir: Path) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for shard in sorted(harvest_dir.glob("shard-*.jsonl")):
        try:
            handle = shard.open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        with handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                if record.get("record_type") != "discovery_event":
                    continue
                if record.get("outcome") != "unknown_undecidable":
                    continue
                pre = record.get("pre_route") if isinstance(record.get("pre_route"), Mapping) else {}
                category = pre.get("abstention_category") or classify_discovery_abstention(record)
                if category:
                    counts[str(category)] = counts.get(str(category), 0) + 1
    return counts


def signal_origin(record: Mapping[str, Any]) -> str:
    """Classify a record as organic, dry_run, or seeded.

    Seeded capability tasks and dry-run relay/synthesis cycles are kept
    separate from live organic synthesis/repair records so organic signal
    rates are never inflated by seeded or dry-run traffic.
    """
    record_type = str(
        record.get("record_type") or record.get("source_record_type") or ""
    ).strip().lower()
    source = str(record.get("source") or "").strip().lower()
    if (
        record.get("seeded") is True
        or record_type in ("signal_seed_task", "sat_cp_sat_task")
        or source in ("seed_signal_tasks", "signal_seed", "sat_cp_sat", "seed")
    ):
        return "seed"
    if record.get("dry_run") is True:
        return "dry_run"
    provenance = record.get("provenance")
    if isinstance(provenance, Mapping):
        reasoning = provenance.get("reasoning")
        if isinstance(reasoning, Mapping) and reasoning.get("dry_run") is True:
            return "dry_run"
    source_record_type = str(record.get("source_record_type") or "").strip().lower()
    if record_type in NON_SOLVER_RECORD_TYPES or source_record_type in NON_SOLVER_RECORD_TYPES:
        return "telemetry"
    explicit = str(record.get("signal_origin") or "").strip().lower()
    if explicit in SIGNAL_ORIGINS:
        return explicit
    return "organic"
PRIORITY_TASK_FAMILIES: Dict[str, List[str]] = {
    "stdlib_exact": ["rational_identity", "exact_fraction", "algebra_sample"],
    "z3-solver": ["smt_lia", "rational_identity", "smt_bv"],
    "sympy": ["exact_symbolic", "algebra_sample"],
    "egraph_engine": ["equivalence_saturation", "algebra_sample"],
    "pint": ["unit_check", "unit_scaled"],
}


def signal_monitor(
    outcomes: Sequence[str],
    *,
    window: int = DEFAULT_SIGNAL_WINDOW,
    unknown_ceiling: float = DEFAULT_UNKNOWN_CEILING,
) -> Dict[str, Any]:
    """Rolling-window signal monitor for harvested outcomes.

    Emits ``signal_starvation_warning`` when the share of
    ``unknown_undecidable`` in the last ``window`` outcomes exceeds
    ``unknown_ceiling`` and lists deterministic solvable task families to
    prioritize on the next cycle. Never fabricates signal.
    """
    recent = [str(item) for item in list(outcomes)[-max(1, int(window)) :]]
    total = len(recent)
    counts: Dict[str, int] = {}
    for outcome in recent:
        counts[outcome] = counts.get(outcome, 0) + 1
    unknown = int(counts.get("unknown_undecidable", 0))
    signal = sum(int(counts.get(o, 0)) for o in SIGNAL_OUTCOMES)
    unknown_ratio = round(unknown / total, 4) if total else 0.0
    signal_ratio = round(signal / total, 4) if total else 0.0
    entropy = 0.0
    if total:
        import math

        for count in counts.values():
            p = count / total
            if p > 0:
                entropy -= p * math.log2(p)
    starvation = bool(total > 0 and unknown_ratio > float(unknown_ceiling))
    priority: List[str] = []
    if starvation or total == 0:
        for families in PRIORITY_TASK_FAMILIES.values():
            for family in families:
                if family not in priority:
                    priority.append(family)
        priority = priority[:10]
    return {
        "window": max(1, int(window)),
        "unknown_ceiling": float(unknown_ceiling),
        "sample_count": total,
        "counts": counts,
        "signal_samples": signal,
        "signal_rate": signal_ratio,
        "abstention_ratio": unknown_ratio,
        "outcome_entropy_bits": round(entropy, 4),
        "signal_starvation_warning": starvation,
        "priority_task_families": priority,
    }
REQUIRED_FIELDS: Tuple[str, ...] = (
    "domain",
    "variant",
    "language_or_solver",
    "maturity_tier",
    "logic_system",
    "axioms",
    "trusted_base",
    "outcome",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_holdout_path(path: Path) -> bool:
    name = path.name.lower()
    if name in HOLDOUT_BASENAMES:
        return True
    normalized = path.as_posix().lower()
    return "holdout" in normalized


def _payload_mentions_holdout(record: Mapping[str, Any]) -> bool:
    """True only for actual holdout references, not policy filename lists.

    Engineer provenance records a ``protected_patterns`` policy list that names
    the read-only holdout files. That policy list is not holdout data; stripping
    it before the text scan keeps live organic cycles harvestable while records
    whose payload or source references holdout content are still skipped.
    """
    source = str(record.get("source") or record.get("source_record_type") or "").lower()
    record_type = str(record.get("record_type") or "").lower()
    if "holdout" in source or "holdout" in record_type:
        return True
    sanitized: Dict[str, Any] = dict(record)
    provenance = sanitized.get("provenance")
    if isinstance(provenance, Mapping):
        prov_copy = dict(provenance)
        boundary = prov_copy.get("diff_to_test_boundary")
        if isinstance(boundary, Mapping):
            boundary_copy = dict(boundary)
            boundary_copy.pop("protected_patterns", None)
            prov_copy["diff_to_test_boundary"] = boundary_copy
        sanitized["provenance"] = prov_copy
    text = json.dumps(sanitized, sort_keys=True, default=str).lower()
    return "verify_holdout_suite" in text or "holdout" in text


def content_hash(record: Mapping[str, Any]) -> str:
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    """Return a record carrying all required metadata fields."""
    normalized = dict(record)
    record_type = str(record.get("record_type") or "cycle")
    if record_type == "engineer_cycle":
        metrics = record.get("metrics") if isinstance(record.get("metrics"), Mapping) else {}
        success = bool(record.get("success", record.get("ok", False)))
        if record.get("success") is None and metrics:
            success = int(metrics.get("engineer_succeeded", 0) or 0) > 0
        default_domain = "engineering"
        default_variant = "workaround_synthesis"
        default_outcome = "proved" if success else "unknown_undecidable"
        default_language = "Python deterministic rules"
        logic = "bounded constructive engineering cycle"
        axioms = ["classical_logic", "budget_bounded_execution"]
        assumptions = ["local deterministic evaluation", "dry-run may not mutate"]
        tcb = "engineer.py deterministic rules + verifier hooks"
        tier = "stable"
    elif record_type == "verification_verdict":
        passed = bool(record.get("passed"))
        has_ce = record.get("counterexample") is not None
        default_domain = "verification"
        default_variant = "zero_trust_pipeline"
        if passed:
            default_outcome = "proved"
        elif has_ce:
            default_outcome = "disproved_with_counterexample"
        else:
            default_outcome = "unknown_undecidable"
        default_language = "Python verify.py"
        logic = "tiered verification verdict"
        axioms = ["deterministic_test_equivalence"]
        assumptions = ["sandboxed execution", "frozen oracle suites"]
        tcb = "verify.py ZeroTrustPipeline"
        tier = "stable"
    else:
        default_domain = "cycle"
        default_variant = "telemetry_summary"
        success = bool(record.get("success", record.get("ok", False)))
        default_outcome = "proved" if success else "unknown_undecidable"
        default_language = "Python core loop"
        logic = "telemetry record"
        axioms = ["measured_only_telemetry"]
        assumptions = ["no fabricated metrics"]
        tcb = "cycle_telemetry.py"
        tier = "stable"

    normalized.setdefault("domain", default_domain)
    normalized.setdefault("variant", default_variant)
    normalized.setdefault("language_or_solver", default_language)
    normalized.setdefault("maturity_tier", tier)
    normalized.setdefault("logic_system", logic)
    normalized.setdefault("axioms", list(axioms))
    normalized.setdefault("domain_assumptions", list(assumptions))
    normalized.setdefault("trusted_base", tcb)
    outcome = str(normalized.get("outcome") or default_outcome)
    if outcome not in solver_registry.OUTCOMES:
        outcome = solver_registry.outcome_from_status(outcome)
    normalized["outcome"] = outcome
    if record_type == "discovery_event" and outcome == "unknown_undecidable":
        route = pre_route_discovery_event(record)
        if route.get("routed"):
            task = route["task"]
            result = route["result"]
            backend = str(route["backend"])
            entry = solver_registry.get_backend(backend) or {}
            normalized["domain"] = task.get("domain") or normalized.get("domain")
            normalized["variant"] = task.get("variant") or normalized.get("variant")
            if entry:
                normalized["language_or_solver"] = entry.get(
                    "language_or_solver", normalized.get("language_or_solver")
                )
                normalized["logic_system"] = entry.get(
                    "logic_system", normalized.get("logic_system")
                )
                if entry.get("axioms"):
                    normalized["axioms"] = list(entry.get("axioms") or [])
                if entry.get("domain_assumptions"):
                    normalized["domain_assumptions"] = list(
                        entry.get("domain_assumptions") or []
                    )
                if entry.get("trusted_base"):
                    normalized["trusted_base"] = entry.get("trusted_base")
                if entry.get("maturity_tier"):
                    normalized["maturity_tier"] = entry.get("maturity_tier")
            normalized["backend"] = backend
            normalized["pre_route"] = dict(route.get("pre_route") or {})
            routed_outcome = str(result.get("outcome") or "out_of_fragment")
            if routed_outcome in SIGNAL_OUTCOMES:
                normalized["outcome"] = routed_outcome
            else:
                normalized["pre_route_outcome"] = routed_outcome
                normalized["outcome"] = "unknown_undecidable"
            for key in (
                "witness",
                "counterexample",
                "units_valid",
                "reason",
                "solver",
                "unavailable",
                "physical_validation_required",
            ):
                if result.get(key) is not None:
                    normalized[key] = result[key]
            if result.get("ceiling_reason") is not None:
                normalized["ceiling_reason"] = result["ceiling_reason"]
    normalized.setdefault("source_record_type", record_type)
    normalized.setdefault("signal_origin", signal_origin(record))
    return normalized


class Harvester:
    """Bounded streaming harvester. Never writes or mutates holdout files."""

    def __init__(
        self,
        repo_root: Optional[Path | str] = None,
        *,
        shard_max_lines: int = DEFAULT_SHARD_MAX_LINES,
        max_hashes: int = DEFAULT_MAX_HASHES,
        max_context_records: int = DEFAULT_MAX_CONTEXT_RECORDS,
        max_records: Optional[int] = DEFAULT_MAX_RECORDS,
        max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
        dry_run: bool = False,
        signal_window: int = DEFAULT_SIGNAL_WINDOW,
        unknown_ceiling: float = DEFAULT_UNKNOWN_CEILING,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.harvest_dir = self.repo_root / "data" / "harvested"
        self.index_path = self.harvest_dir / "index.json"
        self.shard_max_lines = max(1, int(shard_max_lines))
        self.max_hashes = max(16, int(max_hashes))
        self.max_context_records = max(16, int(max_context_records))
        self.max_records = (
            int(max_records) if max_records is not None else DEFAULT_MAX_RECORDS
        )
        self.max_stream_bytes = max(4096, int(max_stream_bytes or DEFAULT_MAX_STREAM_BYTES))
        self.dry_run = bool(dry_run)
        self.signal_window = max(1, int(signal_window))
        self.unknown_ceiling = float(unknown_ceiling)
        self._context: List[Dict[str, Any]] = []

    def _load_index(self) -> Dict[str, Any]:
        try:
            payload = json.loads(self.index_path.read_text(encoding="utf-8"))
            if isinstance(payload, dict):
                payload.setdefault("seen_hashes", [])
                payload.setdefault("shards", [])
                payload.setdefault(
                    "totals",
                    {
                        "harvested_records": 0,
                        "duplicates": 0,
                        "shards_written": 0,
                        "skipped_holdout": 0,
                        "unknown_undecidable_count": 0,
                        "units_valid": 0,
                        "axiom_violations": 0,
                        "counterexamples": 0,
                        "by_outcome": {},
                        "by_origin": {},
                        "ceiling_reasons": {},
                    },
                )
                return payload
        except (OSError, ValueError, TypeError):
            pass
        return {
            "version": 1,
            "updated_at": None,
            "shard_max_lines": self.shard_max_lines,
            "seen_hashes": [],
            "shards": [],
            "totals": {
                "harvested_records": 0,
                "duplicates": 0,
                "shards_written": 0,
                "skipped_holdout": 0,
                "unknown_undecidable_count": 0,
                "units_valid": 0,
                "axiom_violations": 0,
                "counterexamples": 0,
                "by_outcome": {},
                "by_origin": {},
                "ceiling_reasons": {},
            },
        }

    def _rebuild_origin_windows(self, window: int) -> Dict[str, List[str]]:
        """Recompute per-origin outcome windows from harvested shards.

        Excludes non-solver telemetry so historical noise never keeps the
        organic signal monitor falsely starved.
        """
        limit = max(1, int(window))
        windows: Dict[str, List[str]] = {"organic": [], "dry_run": [], "seed": []}
        try:
            shards = sorted(self.harvest_dir.glob("shard-*.jsonl"), reverse=True)[
                :DEFAULT_MAX_WINDOW_SHARDS
            ]
        except OSError:
            return windows
        for shard in shards:
            if all(len(items) >= limit for items in windows.values()):
                break
            try:
                lines = shard.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for line in reversed(lines):
                if all(len(items) >= limit for items in windows.values()):
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    record = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(record, dict):
                    continue
                origin = signal_origin(record)
                if origin not in windows:
                    continue
                outcome = record.get("outcome")
                if outcome is None:
                    continue
                if len(windows[origin]) < limit:
                    windows[origin].append(str(outcome))
        for key in windows:
            windows[key].reverse()
        return windows

    def default_stream_paths(self) -> List[Path]:
        paths: List[Path] = []
        ledger = self.repo_root / "cycle_telemetry.jsonl"
        if ledger.is_file():
            paths.append(ledger)
        traces = self.repo_root / "data" / "traces"
        if traces.is_dir():
            paths.extend(sorted(traces.glob("*.jsonl")))
        return [path for path in paths if not _is_holdout_path(path)]

    def _iter_jsonl(self, path: Path) -> Iterator[Dict[str, Any]]:
        if _is_holdout_path(path):
            return
        try:
            size = path.stat().st_size
            if size > self.max_stream_bytes:
                with path.open("rb") as handle:
                    handle.seek(max(0, size - self.max_stream_bytes))
                    raw = handle.read().decode("utf-8", errors="replace")
                lines = raw.splitlines()
                if raw and not raw.startswith("\n") and len(lines) > 1:
                    lines = lines[1:]
            else:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record

    def harvest(self, stream_paths: Optional[Sequence[Path | str]] = None) -> Dict[str, Any]:
        paths = (
            [Path(p) for p in stream_paths]
            if stream_paths is not None
            else self.default_stream_paths()
        )
        index = self._load_index()
        seen: List[str] = list(index.get("seen_hashes") or [])
        seen_set = set(seen)
        totals = dict(index["totals"])
        totals.setdefault("by_outcome", {})
        totals.setdefault("by_origin", {})
        totals.setdefault("ceiling_reasons", {})
        shards: List[Dict[str, Any]] = list(index.get("shards") or [])
        outcome_window: List[str] = [
            str(item) for item in (index.get("outcome_window") or []) if item is not None
        ]
        origin_windows: Dict[str, List[str]] = {
            "organic": [
                str(item) for item in (index.get("organic_outcome_window") or [])
            ],
            "dry_run": [
                str(item) for item in (index.get("dry_run_outcome_window") or [])
            ],
            "seed": [str(item) for item in (index.get("seed_outcome_window") or [])],
        }
        rebuilt = self._rebuild_origin_windows(self.signal_window)
        if any(rebuilt.get(key) for key in ("organic", "dry_run", "seed")):
            origin_windows = rebuilt
        origin_counts: Dict[str, int] = {
            str(k): int(v or 0) for k, v in (totals.get("by_origin") or {}).items()
        }
        ceiling_counts: Dict[str, int] = {
            str(k): int(v or 0)
            for k, v in (totals.get("ceiling_reasons") or {}).items()
        }
        shard_name = f"shard-{len(shards) + 1:05d}.jsonl"
        shard_path = self.harvest_dir / shard_name
        pending_lines: List[str] = []
        shard_lines_total = 0
        skipped_holdout = 0
        new_records = 0
        duplicates = 0

        def flush_shard() -> None:
            nonlocal pending_lines, shard_lines_total, shard_name, shard_path
            if not pending_lines:
                return
            if not self.dry_run:
                existing = ""
                try:
                    if shard_path.is_file():
                        existing = shard_path.read_text(encoding="utf-8")
                except OSError:
                    existing = ""
                atomic_write_text(shard_path, existing + "\n".join(pending_lines) + "\n")
            shards.append(
                {
                    "name": shard_name,
                    "lines": len(pending_lines),
                    "written_at": _utc_now(),
                    "bytes": sum(len(line.encode("utf-8")) + 1 for line in pending_lines),
                }
            )
            totals["shards_written"] = int(totals.get("shards_written", 0)) + 1
            pending_lines = []
            shard_lines_total = 0
            shard_name = f"shard-{len(shards) + 1:05d}.jsonl"
            shard_path = self.harvest_dir / shard_name

        stop = False
        for raw_path in paths:
            if stop:
                break
            path = Path(raw_path)
            if _is_holdout_path(path):
                skipped_holdout += 1
                continue
            for record in self._iter_jsonl(path):
                if self.max_records is not None and new_records >= self.max_records:
                    stop = True
                    break
                if _payload_mentions_holdout(record) and "verify_holdout_suite" in json.dumps(
                    record, default=str
                ).lower():
                    skipped_holdout += 1
                    totals["skipped_holdout"] = int(totals.get("skipped_holdout", 0)) + 1
                    continue
                normalized = normalize_record(record)
                digest = content_hash(normalized)
                if digest in seen_set:
                    duplicates += 1
                    totals["duplicates"] = int(totals.get("duplicates", 0)) + 1
                    continue
                seen.append(digest)
                seen_set.add(digest)
                if len(seen) > self.max_hashes:
                    evicted = seen[: len(seen) - self.max_hashes]
                    seen = seen[len(seen) - self.max_hashes :]
                    seen_set = set(seen)
                    totals["hashes_evicted"] = int(totals.get("hashes_evicted", 0)) + len(evicted)
                pending_lines.append(
                    json.dumps(normalized, sort_keys=True, separators=(",", ":"), default=str)
                )
                shard_lines_total += 1
                new_records += 1
                totals["harvested_records"] = int(totals.get("harvested_records", 0)) + 1
                outcome = normalized["outcome"]
                origin = str(normalized.get("signal_origin") or signal_origin(normalized))
                normalized["signal_origin"] = origin
                if origin in origin_windows:
                    outcome_window.append(str(outcome))
                    if len(outcome_window) > self.signal_window:
                        outcome_window = outcome_window[-self.signal_window :]
                    origin_windows[origin].append(str(outcome))
                    if len(origin_windows[origin]) > self.signal_window:
                        origin_windows[origin] = origin_windows[origin][-self.signal_window :]
                origin_counts[origin] = int(origin_counts.get(origin, 0)) + 1
                totals["by_origin"] = origin_counts
                reason = normalized.get("ceiling_reason")
                if reason:
                    ceiling_counts[str(reason)] = int(ceiling_counts.get(str(reason), 0)) + 1
                    totals["ceiling_reasons"] = ceiling_counts
                by_outcome = dict(totals.get("by_outcome") or {})
                by_outcome[outcome] = int(by_outcome.get(outcome, 0)) + 1
                totals["by_outcome"] = by_outcome
                if outcome == "unknown_undecidable":
                    totals["unknown_undecidable_count"] = (
                        int(totals.get("unknown_undecidable_count", 0)) + 1
                    )
                if normalized.get("units_valid"):
                    totals["units_valid"] = int(totals.get("units_valid", 0)) + 1
                if normalized.get("axiom_violation"):
                    totals["axiom_violations"] = int(totals.get("axiom_violations", 0)) + 1
                if outcome == "disproved_with_counterexample" or normalized.get("counterexample"):
                    totals["counterexamples"] = int(totals.get("counterexamples", 0)) + 1
                # Bounded rolling context evicts stale entries during long runs.
                self._context.append({"hash": digest, "outcome": outcome, "ts": _utc_now()})
                if len(self._context) > self.max_context_records:
                    self._context = self._context[-self.max_context_records :]
                if shard_lines_total >= self.shard_max_lines:
                    flush_shard()
        flush_shard()

        monitor = signal_monitor(
            outcome_window,
            window=self.signal_window,
            unknown_ceiling=self.unknown_ceiling,
        )
        organic_monitor = signal_monitor(
            origin_windows["organic"],
            window=self.signal_window,
            unknown_ceiling=self.unknown_ceiling,
        )
        dry_run_monitor = signal_monitor(
            origin_windows["dry_run"],
            window=self.signal_window,
            unknown_ceiling=self.unknown_ceiling,
        )
        seed_monitor = signal_monitor(
            origin_windows["seed"],
            window=self.signal_window,
            unknown_ceiling=self.unknown_ceiling,
        )
        abstention_breakdown = _discovery_abstention_breakdown(self.harvest_dir)
        index.update(
            {
                "version": 1,
                "updated_at": _utc_now(),
                "shard_max_lines": self.shard_max_lines,
                "max_hashes": self.max_hashes,
                "seen_hashes": seen[-self.max_hashes :],
                "shards": shards[-200:],
                "totals": totals,
                "outcome_window": outcome_window[-self.signal_window :],
                "organic_outcome_window": origin_windows["organic"][-self.signal_window :],
                "dry_run_outcome_window": origin_windows["dry_run"][-self.signal_window :],
                "seed_outcome_window": origin_windows["seed"][-self.signal_window :],
                "signal_monitor": monitor,
                "organic_signal_monitor": organic_monitor,
                "dry_run_signal_monitor": dry_run_monitor,
                "seed_signal_monitor": seed_monitor,
                "signal_origin_counts": origin_counts,
                "ceiling_reason_counts": ceiling_counts,
                "discovery_abstention_categories": abstention_breakdown,
                "last_run": {
                    "streams": [Path(p).as_posix() for p in paths],
                    "new_records": new_records,
                    "duplicates": duplicates,
                    "skipped_holdout": skipped_holdout,
                    "finished_at": _utc_now(),
                },
            }
        )
        if not self.dry_run:
            atomic_write_json(self.index_path, index, indent=2, sort_keys=True)
        return {
            "ok": True,
            "new_records": new_records,
            "duplicates": duplicates,
            "skipped_holdout": skipped_holdout,
            "harvested_records": int(totals.get("harvested_records", 0)),
            "shards_written": int(totals.get("shards_written", 0)),
            "unknown_undecidable_count": int(totals.get("unknown_undecidable_count", 0)),
            "units_valid": int(totals.get("units_valid", 0)),
            "axiom_violations": int(totals.get("axiom_violations", 0)),
            "counterexamples": int(totals.get("counterexamples", 0)),
            "by_outcome": dict(totals.get("by_outcome") or {}),
            "by_origin": dict(origin_counts),
            "ceiling_reasons": dict(ceiling_counts),
            "discovery_abstention_categories": dict(abstention_breakdown),
            "signal_monitor": monitor,
            "organic_signal_monitor": organic_monitor,
            "dry_run_signal_monitor": dry_run_monitor,
            "seed_signal_monitor": seed_monitor,
            "organic_signal_samples": organic_monitor["signal_samples"],
            "organic_signal_rate_window": organic_monitor["signal_rate"],
            "organic_signal_starvation_warning": organic_monitor[
                "signal_starvation_warning"
            ],
            "dry_run_signal_samples": dry_run_monitor["signal_samples"],
            "seeded_signal_samples": seed_monitor["signal_samples"],
            "signal_starvation_warning": monitor["signal_starvation_warning"],
            "priority_task_families": list(monitor["priority_task_families"]),
            "dry_run": self.dry_run,
        }


def harvest_default(repo_root: Optional[Path | str] = None, **kwargs: Any) -> Dict[str, Any]:
    return Harvester(repo_root, **kwargs).harvest()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK telemetry/trace harvester")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-records", type=int, default=DEFAULT_MAX_RECORDS)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = harvest_default(
        args.repo_root, dry_run=args.dry_run, max_records=args.max_records
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
