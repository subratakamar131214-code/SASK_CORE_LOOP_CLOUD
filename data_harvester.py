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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from atomic_state import atomic_write_json, atomic_write_text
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
DEFAULT_MAX_HASHES = 4000
DEFAULT_MAX_CONTEXT_RECORDS = 512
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
    text = json.dumps(record, sort_keys=True, default=str).lower()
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
    normalized.setdefault("source_record_type", record_type)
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
        max_records: Optional[int] = None,
        dry_run: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else ROOT
        self.harvest_dir = self.repo_root / "data" / "harvested"
        self.index_path = self.harvest_dir / "index.json"
        self.shard_max_lines = max(1, int(shard_max_lines))
        self.max_hashes = max(16, int(max_hashes))
        self.max_context_records = max(16, int(max_context_records))
        self.max_records = int(max_records) if max_records is not None else None
        self.dry_run = bool(dry_run)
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
            },
        }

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
            handle = path.open("r", encoding="utf-8", errors="replace")
        except OSError:
            return
        with handle:
            for line in handle:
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
        shards: List[Dict[str, Any]] = list(index.get("shards") or [])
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

        index.update(
            {
                "version": 1,
                "updated_at": _utc_now(),
                "shard_max_lines": self.shard_max_lines,
                "max_hashes": self.max_hashes,
                "seen_hashes": seen[-self.max_hashes :],
                "shards": shards[-200:],
                "totals": totals,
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
            "dry_run": self.dry_run,
        }


def harvest_default(repo_root: Optional[Path | str] = None, **kwargs: Any) -> Dict[str, Any]:
    return Harvester(repo_root, **kwargs).harvest()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="SASK telemetry/trace harvester")
    parser.add_argument("--repo-root", default=str(ROOT))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--max-records", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)
    summary = harvest_default(
        args.repo_root, dry_run=args.dry_run, max_records=args.max_records
    )
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
