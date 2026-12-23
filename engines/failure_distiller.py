"""Failure Distiller.

Parses ``cycle_telemetry.jsonl`` and test outputs into compact, deduplicated
wall signatures that drive cool-downs and 2-fail demotions.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional

_WALL_PATTERN = re.compile(
    r"([a-zA-Z0-9_.-]+(?:out_of_bounds|exceeded|missing|failed|timeout|regression|violation)[a-zA-Z0-9_.:\-]*)"
)
_FAIL_LINE = re.compile(r"\b(FAILED|ERROR|AssertionError|TimeoutError|SyntaxError)\b", re.I)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def wall_signature(reason: str) -> str:
    """Stable, deduplication-friendly signature for a wall reason."""
    canonical = _canonical(reason)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    label = re.sub(r"[^a-z0-9]+", "_", canonical)[:48].strip("_") or "wall"
    return f"{label}:{digest}"


def _extract_reasons(record: Mapping[str, Any]) -> List[str]:
    reasons: List[str] = []
    for key in ("reason", "wall_reason", "wall_hit_reason", "error", "detail", "issue"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            reasons.append(value.strip())
    for key in (
        "local_workers_out_of_bounds",
        "ram_fraction_out_of_bounds",
        "batch_size_out_of_bounds",
        "cloud_shards_out_of_bounds",
        "tiers_weakened",
    ):
        if record.get(key):
            reasons.append(f"{key}:{record.get(key)}")
    for key in ("reasons", "failures"):
        value = record.get(key)
        if isinstance(value, list):
            reasons.extend(str(item) for item in value if str(item).strip())
    return reasons


class FailureDistiller:
    """Deduplicated wall signature store with cool-down and demotion."""

    def __init__(
        self,
        *,
        cooldown_cycles: int = 3,
        demote_after: int = 2,
        state_path: Optional[Path] = None,
    ) -> None:
        self.cooldown_cycles = max(0, int(cooldown_cycles))
        self.demote_after = max(1, int(demote_after))
        self.state_path = Path(state_path) if state_path else None
        self.walls: Dict[str, Dict[str, Any]] = {}
        self.seed_failures: Dict[str, int] = {}
        self.demoted: List[str] = []
        self._load()

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if not self.state_path or not self.state_path.is_file():
            return
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.walls = dict(payload.get("walls") or {})
        self.seed_failures = dict(payload.get("seed_failures") or {})
        self.demoted = list(payload.get("demoted") or [])

    def save(self) -> None:
        if not self.state_path:
            return
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(
                    {
                        "walls": self.walls,
                        "seed_failures": self.seed_failures,
                        "demoted": self.demoted,
                        "updated_at": _utc_now(),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except OSError:
            return

    # -- ingestion ---------------------------------------------------------

    def ingest_telemetry_path(self, path: Path | str) -> List[Dict[str, Any]]:
        """Distill all wall signatures from a JSONL telemetry ledger."""
        ledger = Path(path)
        if not ledger.is_file():
            return []
        records: List[Dict[str, Any]] = []
        try:
            with ledger.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, Mapping):
                        records.append(dict(item))
        except OSError:
            return []
        return self.distill(records)

    def ingest_test_output(self, text: str, cycle: int = 0) -> List[Dict[str, Any]]:
        """Distill failing lines from pytest/test output text."""
        found: List[Dict[str, Any]] = []
        for line in str(text or "").splitlines():
            if not _FAIL_LINE.search(line):
                continue
            reasons = _WALL_PATTERN.findall(line) or [line]
            for reason in reasons:
                found.append(self.record(reason, cycle=cycle, source="test_output"))
        return found

    def distill(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        cycle: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Deduplicate reason strings from telemetry records."""
        found: List[Dict[str, Any]] = []
        for record in records:
            rec_cycle = cycle
            if rec_cycle is None:
                raw_cycle = record.get("cycle_id", record.get("cycle"))
                try:
                    rec_cycle = int(raw_cycle) if raw_cycle is not None else None
                except (TypeError, ValueError):
                    rec_cycle = None
            for reason in _extract_reasons(record):
                found.append(
                    self.record(
                        reason,
                        cycle=rec_cycle,
                        source=str(record.get("record_type") or record.get("source") or "telemetry"),
                    )
                )
        return found

    # -- walls -------------------------------------------------------------

    def record(
        self,
        reason: str,
        *,
        cycle: Optional[int] = None,
        source: str = "telemetry",
    ) -> Dict[str, Any]:
        sig = wall_signature(reason)
        entry = self.walls.get(sig)
        if entry is None:
            entry = {
                "signature": sig,
                "reason": _canonical(reason)[:240],
                "count": 0,
                "first_cycle": cycle,
                "last_cycle": cycle,
                "last_seen": _utc_now(),
                "sources": [],
            }
            self.walls[sig] = entry
        entry["count"] += 1
        if cycle is not None:
            entry["last_cycle"] = cycle
        entry["last_seen"] = _utc_now()
        if source not in entry["sources"]:
            entry["sources"].append(source)
        return dict(entry)

    def summary(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = sorted(
            self.walls.values(),
            key=lambda item: (-int(item.get("count", 0)), item.get("signature", "")),
        )
        return [dict(row) for row in rows[:limit]]

    def top_reason(self) -> Optional[str]:
        rows = self.summary(1)
        return rows[0]["reason"] if rows else None

    # -- cool-down / demotion ---------------------------------------------

    def _resolve(self, signature: str) -> str:
        return signature if signature in self.walls else wall_signature(signature)

    def is_novel(self, signature: str) -> bool:
        return self._resolve(signature) not in self.walls

    def is_cooled_down(self, signature: str, cycle: Optional[int] = None) -> bool:
        entry = self.walls.get(self._resolve(signature))
        if entry is None:
            return True
        if cycle is None:
            return True
        last = entry.get("last_cycle")
        if last is None:
            return True
        return int(cycle) - int(last) >= self.cooldown_cycles

    def note_seed_failure(self, seed_id: str) -> Dict[str, Any]:
        """Count a recycled-seed failure; demote at the 2-fail threshold."""
        seed_id = str(seed_id)
        count = int(self.seed_failures.get(seed_id, 0)) + 1
        self.seed_failures[seed_id] = count
        demoted = count >= self.demote_after
        if demoted and seed_id not in self.demoted:
            self.demoted.append(seed_id)
        return {
            "seed_id": seed_id,
            "failures": count,
            "demoted": demoted,
            "threshold": self.demote_after,
        }

    def should_demote(self, seed_id: str) -> bool:
        return int(self.seed_failures.get(str(seed_id), 0)) >= self.demote_after
